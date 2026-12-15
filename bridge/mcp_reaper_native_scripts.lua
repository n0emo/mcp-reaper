local json, check, _, context, wire = ...
local separator = package.config:sub(1, 1)
local section = "mcp-reaper-native-scripts"
local terminal = {completed = true, stopped = true, failed = true, lost = true}
local active = {starting = true, running = true, stopping = true}
local max_active, max_records = 16, 64
local max_native_bytes = 64 * 1024 * 1024
local max_wrapper_bytes = 2 * 1024 * 1024
local max_record_bytes = 64 * 1024
local max_callback_bytes = 128 * 1024
local max_inventory_files = 8 * max_records
local terminal_retention_ms = 24 * 60 * 60 * 1000
local function now() return os.time() * 1000 end

local function id(value)
    return type(value) == "string" and #value == 32 and not value:find("[^0-9a-f]")
end

local function owner(script_id)
    if type(script_id) ~= "string" or #script_id ~= 65 then return end
    local instance, token = script_id:match("^([0-9a-f]+)%-([0-9a-f]+)$")
    if id(instance) and id(token) then return instance end
end

local function directory(store, instance)
    return store.instances_directory .. separator .. instance .. separator .. "native-scripts"
end

local function session_key(store)
    return "session:" .. store.directory
end

local function path(store, script_id, extension)
    return directory(store, owner(script_id)) .. separator .. script_id .. extension
end

local function callback_directory(store, instance)
    return store.instances_directory .. separator .. instance .. separator .. "callback-observations"
end

local function callback_path(store, script_id)
    return callback_directory(store, owner(script_id)) .. separator .. script_id .. ".json"
end

local function read(store, script_id, entry, backup)
    local filename = path(store, script_id, backup and ".json.previous" or ".json")
    local read_record = store.read_private_record or store.read_record
    local record, status = read_record(filename, nil, entry)
    if not entry and not backup and status == "absent" and separator == "\\" then
        record = read_record(filename .. ".previous")
    end
    if record and record.script_id == script_id and record.instance_id == owner(script_id)
        and id(record.session_id) and id(record.project_id) and type(record.created_unix_ms) == "number"
        and (terminal[record.state] or active[record.state]) then return record end
end

local function write(store, record)
    local publish = store.publish_private_record or store.publish_record
    return publish(path(store, record.script_id, ".json"), record, max_record_bytes)
end

local function remove_file(filename)
    local removed, _, problem = os.remove(filename)
    return removed or problem == 2
end

local function finish(record, state, failure)
    record.state, record.error, record.finished_unix_ms = state, failure, now()
end

local function reject_handle()
    error("Lua handles cannot cross into a native ReaScript state.", 0)
end

local function describe(problem)
    local message = tostring(problem):sub(1, 4096)
    if not utf8.len(message) then message = message:gsub("[\128-\255]", "?") end
    return (message:gsub("%z", "?"))
end

-- This branch is entered by REAPER in the registered action's own Lua state.
if context.native then
    local store = context.store
    local script_id = context.script_id
    local record = read(store, script_id)
    local owner_key = session_key(store)
    if not record or record.state ~= "starting" or record.session_id ~= reaper.GetExtState(section, owner_key) then return end
    local _, _, section_id, command_id = reaper.get_action_context()
    if section_id ~= 0 or command_id ~= record.command_id then return end

    local native_defer, native_runloop, native_atexit = reaper.defer, reaper.runloop, reaper.atexit
    local action_options = reaper.set_action_options
    local project = reaper.EnumProjects(-1)
    local master = project and reaper.GetMasterTrack(project)
    local master_guid = master and reaper.GetTrackGUID(master)
    local exits, failure, stop_reason, closing, scheduled = {}, nil, nil, false, 0
    local last_seen = 0

    local function run(fn, ...)
        local ok, problem = xpcall(fn, function(err)
            return debug.traceback(describe(err), 2)
        end, ...)
        if not ok and not failure then failure = describe(problem) end
    end

    local function report(message)
        reaper.ShowConsoleMsg("MCP REAPER native script " .. script_id .. ": " .. message .. "\n")
    end

    local callback_events, callback_filename = json.array(), nil
    local callback_fields = {ok = true, calls = true, callback_arg = true, context_retained = true,
        callback_retained = true, detached = true, before = true, after = true, unchanged = true,
        error = true, failure = true}
    local function publish_callbacks()
        local encoded, bytes = pcall(json.encode, {schema_version = 1, script_id = script_id,
            instance_id = record.instance_id, session_id = record.session_id,
            project_id = record.project_id, events = callback_events})
        if not encoded or #bytes > max_callback_bytes then return false end
        if not callback_filename then
            store.private_directory(callback_directory(store, record.instance_id))
            callback_filename = callback_path(store, script_id)
        end
        return store.publish_bytes(callback_filename, bytes, max_callback_bytes, true)
    end
    local function observe_callback(event, fields)
        if type(event) ~= "string" or #event < 1 or #event > 64 or not event:match("^[a-z][a-z0-9_]*$")
            or #callback_events >= 32 then return end
        local entry = {event = event, unix_ms = now()}
        if fields ~= nil then
            check(type(fields) == "table", "Callback observations must be a table.")
            for key, value in pairs(fields) do
                check(callback_fields[key], "Unknown callback observation field: " .. tostring(key))
                local kind = type(value)
                check(value == nil or kind == "string" or kind == "number" or kind == "boolean",
                    "Callback observation values must be scalar.")
                if kind == "string" then value = value:sub(1, 512) end
                entry[key] = value
            end
        end
        callback_events[#callback_events + 1] = entry
        if not publish_callbacks() then
            callback_events[#callback_events] = nil
            report("Could not publish a callback observation.")
        end
    end

    local function project_exists()
        local index = 0
        while true do
            local pointer = reaper.EnumProjects(index)
            if not pointer then return false end
            if pointer == project then
                local current = reaper.GetMasterTrack(pointer)
                return current and current == master and reaper.GetTrackGUID(current) == master_guid
            end
            index = index + 1
        end
    end

    local function may_run()
        if failure or stop_reason then return false end
        local requested = reaper.GetExtState(section, script_id)
        if requested ~= "running" then
            stop_reason = requested ~= "" and requested or "The managed action lost its running token."
        elseif reaper.GetExtState(section, owner_key) ~= record.session_id then
            stop_reason = "The originating bridge session ended."
        elseif not project_exists() then
            stop_reason = "The originating REAPER project tab closed."
        end
        return not stop_reason
    end

    local function schedule(native, fn)
        check(type(fn) == "function", "A native ReaScript callback must be a function.")
        if closing or failure or stop_reason then return end
        scheduled = scheduled + 1
        return native(function()
            scheduled = scheduled - 1
            if may_run() then
                local timestamp = now()
                if timestamp > last_seen then
                    last_seen = timestamp
                    record.last_callback_unix_ms = timestamp
                    if not write(store, record) then report("Could not publish the callback timestamp.") end
                end
                run(fn)
            end
        end)
    end

    native_atexit(function()
        closing = true
        for index = 1, #exits do run(exits[index]) end
        local requested = reaper.GetExtState(section, script_id)
        if requested ~= "" and requested ~= "running" then stop_reason = stop_reason or requested end
        if scheduled > 0 then stop_reason = stop_reason or "REAPER ended the action with callbacks pending." end
        reaper.SetExtState(section, script_id, "exited", false)
        if failure then finish(record, "failed", failure)
        elseif stop_reason then finish(record, "stopped", stop_reason)
        else finish(record, "completed") end
        if write(store, record) then reaper.DeleteExtState(section, script_id, false)
        else report("Could not publish the native exit status.") end
    end)
    if action_options then action_options(1) end
    record.state, record.started_unix_ms = "running", now()
    if not write(store, record) then
        failure = "Could not publish the native launch status."
        return
    end
    reaper.SetExtState(section, script_id, "running", false)

    reaper.defer = function(fn) return schedule(native_defer, fn) end
    reaper.runloop = function(fn) return schedule(native_runloop, fn) end
    reaper.atexit = function(fn)
        check(type(fn) == "function", "A native ReaScript exit callback must be a function.")
        check(not closing, "The native ReaScript is already exiting.")
        exits[#exits + 1] = fn
    end
    if action_options then
        reaper.set_action_options = function(flags)
            return action_options((flags & ~3) | 1)
        end
    end

    run(function()
        local args = wire.decode(json.decode(context.arguments), reject_handle)
        local chunk = assert(load(context.source, record.source_name or "@managed-native-script", "t", _G))
        _G.mcp = {args = args, script_id = script_id, project = project,
            instance_id = record.instance_id, session_id = record.session_id, project_id = record.project_id,
            observe_callback = observe_callback}
        chunk(table.unpack(args, 1, args.n))
    end)
    return
end

local store, instance, session = context.store, context.instance_id, context.session_id
local handlers, pending, stop_attempted = {}, {}, {}
local profile = reaper.GetResourcePath()
local owner_key = session_key(store)
local function options(args, allowed)
    check(json.is_object(args), "Invalid native ReaScript arguments.")
    for key in pairs(args) do check(allowed[key], "Unexpected native ReaScript argument: " .. key) end
end

local function public(record)
    local result = {}
    for _, key in ipairs({"script_id", "instance_id", "session_id", "project_id", "state", "source_name",
        "section_id", "command_id", "named_command", "created_unix_ms", "started_unix_ms",
        "finished_unix_ms", "error"}) do result[key] = record[key] end
    if active[record.state] and record.instance_id ~= instance then
        local manifest = store.manifest(record.instance_id)
        if not manifest or type(manifest.heartbeat_unix_ms) ~= "number"
            or now() - manifest.heartbeat_unix_ms >= 10000 then
            result.state = "unreachable"
            result.error = "The originating bridge stopped responding. Native callbacks may still be running."
        end
    end
    return result
end

local function cleanup(record)
    if not record.cleanup_pending then return true end
    if record.profile ~= profile then return false end
    if record.instance_id ~= instance then
        local manifest = store.manifest(record.instance_id)
        if not manifest or manifest.instance_id ~= record.instance_id or manifest.session_id ~= record.session_id
            or store.process_alive(manifest) ~= false then return false end
    end

    local wrapper = path(store, record.script_id, ".lua")
    local state, files = store.scoped_inventory(directory(store, record.instance_id), max_inventory_files)
    if state ~= "readable" then return false end
    local item = files[record.script_id .. ".lua"]
    if item and item.kind ~= "file" then return false end
    if not record.unregistered then
        if record.registration_attempted ~= false then
            local result = reaper.AddRemoveReaScript(false, 0, wrapper, true)
            if type(result) ~= "number" or result <= 0 then
                if not record.named_command then return false end
                local command = reaper.NamedCommandLookup(record.named_command)
                -- Named lookups can stay cached once the action has been removed.
                if command > 0 and reaper.kbd_getTextFromCmd(command, 0) ~= "" then return false end
            end
        end
        record.unregistered = true
        if not write(store, record) then return false end
    end
    if not remove_file(wrapper) then return false end
    record.cleanup_pending = nil
    record.cleanup_settled_unix_ms = now()
    return write(store, record)
end

local function refresh(record)
    if active[record.state] and record.instance_id ~= instance then
        local manifest = store.manifest(record.instance_id)
        if manifest and manifest.instance_id == record.instance_id and manifest.session_id == record.session_id
            and store.process_alive(manifest) == false then
            finish(record, "lost", "The originating REAPER process ended without recording a native exit.")
        end
    end
    return record
end

local function visit(instance_id, visitor)
    local seen = {}
    local state, entries = store.scoped_inventory(directory(store, instance_id), max_inventory_files)
    if state ~= "readable" then return end
    for filename in pairs(entries) do
        local script_id = filename:match("^([0-9a-f%-]+)%.json$")
            or (separator == "\\" and filename:match("^([0-9a-f%-]+)%.json%.previous$"))
        if owner(script_id) == instance_id and not seen[script_id] then
            seen[script_id] = true
            local record = read(store, script_id)
            if record then visitor(refresh(record)) end
        end
    end
end

local function all(visitor, local_only, recovery)
    if local_only then visit(instance, visitor); return end
    for _, instance_id in ipairs(store.instances(512)) do
        if id(instance_id) then
            -- Skip empty directories only for periodic recovery. Any candidate
            -- still goes through the validated inventory before use.
            local empty = false
            if recovery and separator == "/" and type(reaper.EnumerateFiles) == "function" then
                local path = directory(store, instance_id)
                reaper.EnumerateFiles(path, -1)
                empty = not reaper.EnumerateFiles(path, 0)
            end
            if not empty then visit(instance_id, visitor) end
        end
    end
end

local function inventory(parent)
    local state, files = store.scoped_inventory(parent, max_inventory_files)
    check(state == "absent" or state == "readable",
        "The native ReaScript journal inventory could not be verified; no script was started.")
    for _, entry in pairs(files) do
        check(entry.kind == "file", "The native ReaScript journal contains an unsafe entry; no script was started.")
    end
    return files
end

local function native_inventory()
    return inventory(directory(store, instance)), inventory(callback_directory(store, instance))
end

local function plausible_time(time, earliest, latest)
    return type(time) == "number" and math.tointeger(time) and type(earliest) == "number"
        and type(latest) == "number" and time >= earliest and time <= latest
end

local function verify_callback(record, entry, backup)
    if not entry then return true end
    local filename = callback_path(store, record.script_id) .. (backup and ".previous" or "")
    local cap = record.journal_version == 1 and max_callback_bytes or max_wrapper_bytes
    local proof = store.read_private_record(filename, cap, entry)
    if not proof or proof.schema_version ~= 1 or proof.script_id ~= record.script_id
        or proof.instance_id ~= record.instance_id or proof.session_id ~= record.session_id
        or proof.project_id ~= record.project_id or not json.is_array(proof.events)
        or #proof.events < 1 or #proof.events > 32 then return false end
    local previous = record.created_unix_ms
    for _, event in ipairs(proof.events) do
        if not json.is_object(event) or type(event.event) ~= "string" or #event.event > 64
            or not event.event:match("^[a-z][a-z0-9_]*$")
            or not plausible_time(event.unix_ms, previous, record.finished_unix_ms) then return false end
        previous = event.unix_ms
    end
    return true
end

local function erase_history(record, files, callbacks, settled_lost)
    local script_id = record.script_id
    local name, backup = script_id .. ".json", script_id .. ".json.previous"
    if (record.instance_id ~= instance and not settled_lost) or record.cleanup_pending
        or (record.state == "lost" and not settled_lost)
        or not plausible_time(record.created_unix_ms, 1, now())
        or not plausible_time(record.finished_unix_ms, record.created_unix_ms, now())
        or files[script_id .. ".lua"] or (files[name] and files[backup]) then return false end
    for _, entries in ipairs({files, callbacks}) do
        for entry in pairs(entries) do
            if entry:lower():sub(1, #script_id + 1) == script_id .. "." and entry ~= name and entry ~= backup then
                return false
            end
        end
    end
    if not verify_callback(record, callbacks[name]) or not verify_callback(record, callbacks[backup], true) then
        return false
    end
    local proof_path = callback_path(store, script_id)
    for _, entry in ipairs({backup, name}) do
        if callbacks[entry] then
            if not remove_file(proof_path .. (entry == backup and ".previous" or "")) then return false end
            callbacks[entry] = nil
        end
    end
    local record_path = path(store, script_id, ".json")
    for _, entry in ipairs({backup, name}) do
        if files[entry] then
            if not remove_file(record_path .. (entry == backup and ".previous" or "")) then return false end
            files[entry] = nil
        end
    end
    return true
end

local function reservation_growth(resident, bound)
    -- One replacement and one concurrently present atomic publication temp.
    return math.max(0, bound - resident) + bound
end

local function maintain(files, callbacks)
    local cutoff = now() - terminal_retention_ms
    local records = {}
    for name in pairs(files) do
        local script_id = name:match("^([0-9a-f%-]+)%.json$")
        if owner(script_id) == instance then
            local record = read(store, script_id, files[name])
            if record and terminal[record.state] and record.journal_version == 1
                and plausible_time(record.cleanup_settled_unix_ms, record.finished_unix_ms or now(), now())
                and record.finished_unix_ms <= cutoff and erase_history(record, files, callbacks) then
                record = nil
            end
            records[script_id] = record
        end
    end
    local count, active_count, bytes, seen = 0, 0, 0, {}
    for _, entries in ipairs({files, callbacks}) do
        for name, entry in pairs(entries) do
            local script_id = name:match("^([0-9a-f%-]+)%.")
            if owner(script_id) ~= instance then
                count = count + 1
            elseif not seen[script_id] then
                count, seen[script_id] = count + 1, true
            end
            bytes = bytes + entry.size
        end
    end
    for script_id in pairs(seen) do
        local record = records[script_id]
        local journal = files[script_id .. ".json"] or files[script_id .. ".json.previous"]
        if not record and journal and not files[script_id .. ".json"] and separator == "\\" then
            record = read(store, script_id, journal, true)
        end
        if not record or active[record.state] or record.cleanup_pending or record.state == "lost" then
            if record and active[record.state] then active_count = active_count + 1 end
            local proof = callbacks[script_id .. ".json"] or callbacks[script_id .. ".json.previous"]
            bytes = bytes + reservation_growth(journal and journal.size or 0, max_record_bytes)
                + reservation_growth(proof and proof.size or 0, max_callback_bytes)
        end
    end
    return count, active_count, bytes
end

local function startup_scan() maintain(native_inventory()) end
if context.defer_scan then context.defer_scan(startup_scan) else pcall(startup_scan) end

local function lookup(args, target)
    options(args, {script_id = true})
    context.check_target(target)
    check(owner(args.script_id), "Invalid native ReaScript ID.")
    local record = read(store, args.script_id)
    check(record, "The native ReaScript record is unknown or has been forgotten.")
    check(not target or not target.project_id or target.project_id == record.project_id,
        "The native ReaScript belongs to a different project.")
    return refresh(record)
end

local function request_stop(record, reason, invoke)
    local token = reaper.GetExtState(section, record.script_id)
    if record.state ~= "stopping" then
        record.state = "stopping"
        check(write(store, record), "Could not publish the native stop request.")
    end
    if token == "running" then reaper.SetExtState(section, record.script_id, reason, false) end
    -- The running token and both action identity checks are required. The wrapper also
    -- refuses any second launch after the journal leaves the starting state.
    if invoke and token ~= "" and token ~= "exited" and not stop_attempted[record.script_id]
        and type(reaper.set_action_options) == "function" and record.named_command
        and record.command_id == reaper.NamedCommandLookup(record.named_command)
        and reaper.kbd_getTextFromCmd(record.command_id, 0) ~= ""
        and record.named_command == "_" .. (reaper.ReverseNamedCommandLookup(record.command_id) or "") then
        stop_attempted[record.script_id] = true
        reaper.Main_OnCommand(record.command_id, 0)
    end
end

local function stop_in_background(record, reason, invoke)
    local ok, problem = pcall(request_stop, record, reason, invoke)
    if not ok then context.report_cleanup(context.diagnostic(problem)) end
end

local function make_wrapper(record, source, args)
    local prefix = context.source_directory
    local quote = function(value) return string.format("%q", value) end
    return table.concat({
        "local prefix = " .. quote(prefix),
        "local function check(ok, err) if not ok then error(err, 0) end end",
        "local json = dofile(prefix .. 'mcp_reaper_json.lua')",
        "local store = assert(loadfile(prefix .. 'mcp_reaper_runtime_store.lua'))(json, check, "
            .. quote(store.root) .. ", " .. quote(instance) .. ", " .. quote(session) .. ", true)",
        "local wire = assert(loadfile(prefix .. 'mcp_reaper_runtime_wire.lua'))(json, check)",
        "assert(loadfile(prefix .. 'mcp_reaper_native_scripts.lua'))(json, check, nil, {native = true, store = store,",
        "script_id = " .. quote(record.script_id) .. ", source = " .. quote(source) .. ", arguments = "
            .. quote(json.encode(args or json.array())) .. "}, wire)",
        "",
    }, "\n")
end

function handlers.start_native_script(args, target)
    options(args, {source = true, source_name = true, args = true})
    check(type(args.source) == "string" and #args.source > 0 and #args.source <= 256 * 1024
        and not args.source:find("%z"), "Provide between 1 and 262144 bytes of native Lua source without NUL bytes.")
    check(args.source_name == nil or type(args.source_name) == "string"
        and #args.source_name >= 1 and #args.source_name <= 256 and not args.source_name:find("%z"),
        "Invalid native Lua source name.")
    wire.decode(args.args, reject_handle)
    local project = context.target_project(target)
    local script_id = instance .. "-" .. context.new_id()
    local record = {script_id = script_id, instance_id = instance, session_id = session, project_id = project.id,
        state = "starting", source_name = args.source_name, created_unix_ms = now(), section_id = 0,
        cleanup_pending = true, profile = profile, journal_version = 1, registration_attempted = false}
    local wrapper = make_wrapper(record, args.source, args.args)
    local journal = json.encode(record)
    check(#wrapper <= max_wrapper_bytes, "The native script wrapper exceeds its size limit.")
    check(#journal <= max_record_bytes, "The native script journal exceeds its size limit.")
    local files, callbacks = native_inventory()
    local count, active_count, bytes = maintain(files, callbacks)
    check(active_count < max_active, "Too many active native ReaScripts.")
    check(count < max_records, "Forget terminal native ReaScript records before starting another.")
    local needed = #wrapper + #journal + reservation_growth(#journal, max_record_bytes)
        + reservation_growth(0, max_callback_bytes)
    check(bytes + needed <= max_native_bytes,
        "The native ReaScript journal quota is full of pinned evidence; no script was started.")
    for _, entries in ipairs({files, callbacks}) do
        for name in pairs(entries) do
            check(name:lower():sub(1, #script_id + 1) ~= script_id .. ".", "The native script ID is already in use.")
        end
    end
    store.private_directory(directory(store, instance))
    check(store.publish_bytes(path(store, script_id, ".json"), journal, max_record_bytes, true),
        "Could not create the native ReaScript journal.")
    pending[script_id] = true
    local filename = path(store, script_id, ".lua")
    local ok, issue = pcall(function()
        check(store.publish_bytes(filename, wrapper, max_wrapper_bytes, true), "Could not write the native script wrapper.")
        record.registration_attempted = true
        if not write(store, record) then
            record.registration_attempted = false
            error("Could not publish the native action registration intent.", 0)
        end
        local command = reaper.AddRemoveReaScript(true, 0, filename, true)
        check(command > 0, "REAPER could not register the native script action.")
        local named = reaper.ReverseNamedCommandLookup(command)
        check(type(named) == "string" and named ~= "", "REAPER did not return a named script action.")
        record.command_id, record.named_command = command, "_" .. named
        check(record.command_id == reaper.NamedCommandLookup(record.named_command),
            "REAPER did not resolve the registered script action.")
        check(write(store, record), "Could not publish the native action identity.")
        context.selected(project, function() reaper.Main_OnCommand(command, 0) end, false)
    end)
    local current = read(store, script_id)
    if current and current.state ~= "starting" then return {script = public(current)} end
    finish(record, "failed", ok and "The launched native script did not acknowledge startup." or context.diagnostic(issue))
    check(write(store, record), "Could not publish the failed native launch.")
    return {script = public(record)}
end

function handlers.get_native_script(args, target)
    return {script = public(lookup(args, target))}
end

function handlers.list_native_scripts(args, target)
    options(args, {})
    context.check_target(target)
    local scripts = json.array()
    local function sort()
        table.sort(scripts, function(a, b)
            if a.created_unix_ms == b.created_unix_ms then return a.script_id > b.script_id end
            return a.created_unix_ms > b.created_unix_ms
        end)
        for index = #scripts, max_records + 1, -1 do scripts[index] = nil end
    end
    all(function(record)
        if not target or not target.project_id or target.project_id == record.project_id then
            scripts[#scripts + 1] = public(record)
            if #scripts >= 2 * max_records then sort() end
        end
    end, target and target.instance_id ~= nil)
    sort()
    return {scripts = scripts}
end

function handlers.stop_native_script(args, target)
    local record = lookup(args, target)
    if terminal[record.state] then return {script = public(record)} end
    check(record.instance_id == instance, "Select the originating live REAPER instance to stop this script.")
    request_stop(record, "A stop was requested.", true)
    return {script = public(read(store, record.script_id) or record)}
end

function handlers.forget_native_script(args, target)
    local record = lookup(args, target)
    if record.instance_id ~= instance then
        -- A lost record belongs to a definitively ended process. The cleanup
        -- path below still verifies that owner's manifest and process identity
        -- before touching its wrapper or action registry. Other foreign terminal
        -- states remain owner-only so another live instance cannot forget them.
        check(record.state == "lost", "Select the originating REAPER instance to forget this native ReaScript.")
    end
    check(terminal[record.state], "Only a settled terminal native ReaScript can be forgotten.")
    check(record.state ~= "lost" or not record.cleanup_pending,
        "A lost native ReaScript with unconfirmed cleanup cannot be forgotten.")
    check(cleanup(record), "The managed action or its wrapper could not be removed from its owning REAPER profile.")
    -- A settled lost record is recovered from its own instance directory. Keep
    -- every other foreign state owner-only; the cleanup check above requires
    -- the owning process identity to be confirmed dead before this path runs.
    local files, callbacks
    if record.instance_id == instance then
        files, callbacks = native_inventory()
    else
        files = inventory(directory(store, record.instance_id))
        callbacks = inventory(callback_directory(store, record.instance_id))
    end
    check(erase_history(record, files, callbacks, record.instance_id ~= instance),
        "Could not forget the native ReaScript record and callback evidence.")
    pending[record.script_id], stop_attempted[record.script_id] = nil, nil
    return {forgotten = true}
end

-- Startup maintenance runs once before the first periodic scan.
local next_tick, next_recovery, next_retention = 0, 0, reaper.time_precise() + 60
local function tick(skip_scans)
    if reaper.GetExtState(section, owner_key) ~= session then reaper.SetExtState(section, owner_key, session, false) end
    local clock = reaper.time_precise()
    if clock < next_tick then return end
    next_tick = clock + 0.25
    if not skip_scans and clock >= next_recovery then
        all(function(record)
            if record.instance_id == instance then
                if record.cleanup_pending or active[record.state] then pending[record.script_id] = true end
            elseif terminal[record.state] and record.cleanup_pending then
                cleanup(record)
            end
        end, false, true)
        next_recovery = reaper.time_precise() + 5
    end
    if not skip_scans and clock >= next_retention then
        next_retention = clock + 60
        pcall(function() maintain(native_inventory()) end)
    end
    for script_id in pairs(pending) do
        local record = read(store, script_id)
        if not record then
            pending[script_id], stop_attempted[script_id] = nil, nil
        elseif terminal[record.state] then
            if cleanup(record) then pending[script_id], stop_attempted[script_id] = nil, nil end
        elseif reaper.GetExtState(section, script_id) == "exited" then
            finish(record, "lost", "REAPER ended this action without recording its native exit outcome.")
            if write(store, record) then reaper.DeleteExtState(section, script_id, false) end
        elseif record.state == "stopping" then
            stop_in_background(record, "A stop was requested.", true)
        elseif record.state == "running" then
            if record.session_id ~= session then
                stop_in_background(record, "The originating bridge session ended.", true)
            elseif not context.project_by_id(record.project_id) then
                stop_in_background(record, "The originating REAPER project tab closed.", true)
            end
        end
    end
end

local function shutdown()
    if reaper.GetExtState(section, owner_key) ~= session then return end
    reaper.DeleteExtState(section, owner_key, false)
    for script_id in pairs(pending) do
        local record = read(store, script_id)
        if record and record.session_id == session then
            if terminal[record.state] then cleanup(record)
            else stop_in_background(record, "The originating bridge session ended.", false) end
        end
    end
end

return {handlers = handlers, tick = tick, shutdown = shutdown}
