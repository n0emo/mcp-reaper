local json, check, common, context = ...
local store = context.store
local separator = package.config:sub(1, 1)
local windows = separator == "\\"
local directory = store.directory .. separator .. "edit-requests"
local running, cached = {}, {}
local reserved_outcomes = 0
local max_outcome_bytes = 1536 * 1024
local max_journal_file_bytes = 2 * 1024 * 1024
local max_journal_files = 512
local max_journal_bytes = 128 * 1024 * 1024
local terminal_retention_ms = 24 * 60 * 60 * 1000
local journal_version = 1
local internal_fields = {"journal_version", "journal_created_unix_ms", "journal_updated_unix_ms", "journal_instance_id"}

local grouped_tools = {
    create_midi_item = "legacy", create_midi_notes = "legacy",
    edit_midi_events = "midi_json", replace_midi_raw = "midi_json",
    create_track = "track_json", set_track = "track_json", move_track = "track_json",
    delete_track = "track_json", set_track_folder_structure = "track_json",
    set_track_group = "track_json", create_track_route = "track_json",
    set_track_route = "track_json", delete_track_route = "track_json",
    set_project_notes = "v013_json", create_project_marker = "v013_json",
    set_project_marker = "v013_json", delete_project_marker = "v013_json",
    set_tempo_marker = "v013_json", delete_tempo_marker = "v013_json",
    create_empty_item = "v013_json", set_item = "v013_json", split_item = "v013_json",
    delete_item = "v013_json", set_take = "v013_json",
    set_stretch_marker = "v013_json", delete_stretch_markers = "v013_json",
}

local single_tools = {
    set_track_property = "track_json", set_track_state_chunk = "track_json",
    add_track_fx = "track_json", delete_track_fx = "track_json", transfer_track_fx = "track_json",
    set_track_fx = "track_json", set_track_fx_parameters = "track_json",
    replace_track_fx_chain = "track_json", set_track_fx_config = "track_json", set_track_fx_pin = "track_json",
    set_track_envelope = "track_json", ensure_track_fx_envelope = "track_json",
    edit_track_envelope_points = "track_json", create_track_automation_item = "track_json",
    set_track_automation_item = "track_json", execute_lua = "execution_json",
    execute_lua_typed = "v013_json", call_api = "v013_json",
    start_lua_job = "v013_json", cancel_job = "v013_json", release_resource = "v013_json",
    start_native_script = "v013_json", stop_native_script = "v013_json",
    start_reaimgui_size_callback = "v013_json",
    select_project = "v013_json", create_project = "v013_json", open_project = "v013_json",
    save_project = "v013_json", close_project = "v013_json", set_project_properties = "v013_json",
    set_timeline_range = "v013_json", set_project_ext_state = "v013_json",
    import_audio_item = "v013_json", add_audio_take = "v013_json", set_take_source = "v013_json",
    add_take_fx = "v013_json", delete_take_fx = "v013_json", transfer_take_fx = "v013_json",
    set_take_fx = "v013_json", set_take_fx_parameter = "v013_json", set_take_fx_config = "v013_json",
    set_take_fx_pin = "v013_json", replace_take_fx_chain = "v013_json",
    set_transport = "v013_json", set_render_settings = "v013_json", start_render = "v013_json",
    start_audio_analysis = "v013_json", set_arrange_view = "v013_json", run_action = "v013_json",
    open_midi_editor = "v013_json", show_take_fx_window = "v013_json",
}

-- These effects are possible once a handler starts. The bridge cannot inspect arbitrary native actions.
local effects = {
    execute_lua = {"unclassified"}, execute_lua_typed = {"unclassified"}, call_api = {"unclassified"},
    start_lua_job = {"background_work", "unclassified"}, cancel_job = {"background_work", "unclassified"},
    release_resource = {"resource_lifetime", "unclassified"},
    start_native_script = {"background_work", "unclassified"}, stop_native_script = {"background_work", "unclassified"},
    start_reaimgui_size_callback = {"ui", "background_work"},
    select_project = {"ui"}, create_project = {"ui"}, open_project = {"ui", "file_io"},
    save_project = {"file_io"}, close_project = {"ui"}, set_timeline_range = {"ui"},
    import_audio_item = {"file_io"}, add_audio_take = {"file_io"}, set_take_source = {"file_io"},
    set_transport = {"transport"}, start_render = {"file_io", "background_work"},
    start_audio_analysis = {"background_work"}, set_arrange_view = {"ui"}, run_action = {"ui", "unclassified"},
    open_midi_editor = {"ui"}, show_take_fx_window = {"ui"}, set_track_state_chunk = {"unclassified"},
    add_track_fx = {"plug_in"}, delete_track_fx = {"plug_in"}, transfer_track_fx = {"plug_in"},
    set_track_fx = {"plug_in"}, set_track_fx_parameters = {"plug_in"}, replace_track_fx_chain = {"plug_in"},
    set_track_fx_config = {"plug_in"}, set_track_fx_pin = {"plug_in"}, ensure_track_fx_envelope = {"plug_in"},
    add_take_fx = {"plug_in"}, delete_take_fx = {"plug_in"}, transfer_take_fx = {"plug_in"},
    set_take_fx = {"plug_in"}, set_take_fx_parameter = {"plug_in"}, set_take_fx_config = {"plug_in"},
    set_take_fx_pin = {"plug_in"}, replace_take_fx_chain = {"plug_in"},
}

local action_sections = {main = 0, midi_editor = 32060, midi_event_list = 32061, media_explorer = 32063}

-- A newly qualified context route requires an explicit instance and project on the
-- same request. Do not let an unpinned edit borrow the active tab merely to make a
-- proposed section appear available.
local function context_route(section)
    local id = action_sections[section] or section
    if type(id) ~= "number" or id % 1 ~= 0 then return false end
    return id ~= 0 and id ~= 32060 and id ~= 32061 and id ~= 32063
end

local function request_id(value)
    check(type(value) == "string" and #value <= 128 and value:match("^[A-Za-z0-9_-]+$"), "Invalid edit request ID.")
    return value
end

local function journal_directory(owner)
    return owner and (store.instances_directory .. separator .. owner .. separator .. "edit-requests") or directory
end

local function filename(id, phase)
    -- Use the same collision rules on systems with case-insensitive filesystems.
    return "edit-" .. id:lower() .. "." .. phase .. ".json"
end

local function path(id, phase, owner)
    return journal_directory(owner) .. separator .. filename(id, phase)
end

local function inventory(parent)
    local state, entries = store.scoped_inventory(parent, max_journal_files)
    check(state == "readable" or state == "absent",
        "The edit-request journal quota is full or its inventory could not be verified; no edit was dispatched.")
    return entries
end

local function read_entry(parent, name, entry)
    if not entry or entry.kind ~= "file" or entry.size > max_journal_file_bytes then return nil end
    return store.read_private_record(parent .. separator .. name, max_journal_file_bytes, entry)
end

local function read(id, phase, owner, entries)
    local name = filename(id, phase)
    local entry = entries[name]
    if not entry and windows and phase ~= "retiring" then
        name = name .. ".previous"
        entry = entries[name]
    end
    if not entry then return nil end
    local record = read_entry(journal_directory(owner), name, entry)
    check(record, "Could not read the edit request journal. It will not be replayed.")
    check(record.request_id == id, "This edit request ID collides with another ID; use its original spelling.")
    return record
end

local function same(left, right)
    if left == right then return true end
    if type(left) ~= "table" or type(right) ~= "table" or left == json.null or right == json.null
        or json.is_array(left) ~= json.is_array(right) then return false end
    for key, value in pairs(left) do if not same(value, right[key]) then return false end end
    for key in pairs(right) do if left[key] == nil then return false end end
    return true
end

local terminal_states = {completed = true, failed = true, partial = true}

local function valid_owner(record, owner)
    return store.is_id(record.session_id) and store.is_id(record.project_id)
        and (record.journal_instance_id == nil or record.journal_instance_id == owner)
end

local function valid_times(record, now)
    local created, updated = record.journal_created_unix_ms, record.journal_updated_unix_ms
    return record.journal_version == journal_version and type(created) == "number" and type(updated) == "number"
        and math.tointeger(created) and math.tointeger(updated)
        and created > 0 and created <= updated and updated <= now
end

local function matching(start, result, owner)
    return start.request_id == result.request_id and valid_owner(start, owner) and valid_owner(result, owner)
        and json.is_object(start.target) and start.target.instance_id == owner
        and (not start.target.project_id or start.target.project_id == start.project_id)
        and start.session_id == result.session_id and start.project_id == result.project_id
        and start.journal_version == result.journal_version
        and start.journal_created_unix_ms == result.journal_created_unix_ms
        and start.journal_updated_unix_ms == start.journal_created_unix_ms
end

local function retention_header(name, entry)
    local saved = cached[name]
    if saved and saved.identity == entry.identity then return saved.record end
    local record = read_entry(directory, name, entry)
    local header
    if record then
        header = {request_id = record.request_id, state = record.state, session_id = record.session_id,
            project_id = record.project_id, target = record.target}
        for _, field in ipairs(internal_fields) do header[field] = record[field] end
    end
    cached[name] = {identity = entry.identity, record = header}
    return header
end

local function maintain(entries)
    local count, total_bytes, records = 0, 0, {}
    for name in pairs(cached) do if not entries[name] then cached[name] = nil end end
    for name, entry in pairs(entries) do
        check(entry.kind == "file", "The edit-request journal contains an unsafe entry; no edit was dispatched.")
        check(entry.size <= max_journal_file_bytes,
            "The edit-request journal quota is full or an entry exceeds its per-file size limit; no edit was dispatched.")
        count, total_bytes = count + 1, total_bytes + entry.size
        local lower, phase, suffix = name:lower():match("^edit%-([a-z0-9_-]+)%.([a-z]+)%.json(.*)$")
        if lower and #lower <= 128 and (phase == "started" or phase == "outcome" or phase == "retiring") then
            local pair = records[lower] or {}
            records[lower] = pair
            if suffix ~= "" or name ~= filename(lower, phase) then
                pair.contested = true
            else
                local record = retention_header(name, entry)
                if record and type(record.request_id) == "string" and record.request_id:match("^[A-Za-z0-9_-]+$")
                    and record.request_id:lower() == lower then
                    pair[phase] = {record = record, name = name, size = entry.size}
                else
                    pair.contested = true
                end
            end
        end
    end
    local function remove(row)
        if not os.remove(directory .. separator .. row.name) then return false end
        count, total_bytes = count - 1, total_bytes - row.size
        entries[row.name], cached[row.name] = nil, nil
        return true
    end
    local now = os.time() * 1000
    local owner = context.instance_id
    for lower, pair in pairs(records) do
        local last = pair.retiring or pair.outcome
        local result = last and last.record
        if result and not running[lower] and not pair.contested and not (pair.retiring and pair.outcome)
            and terminal_states[result.state] and valid_owner(result, owner) and valid_times(result, now)
            and now >= result.journal_updated_unix_ms + terminal_retention_ms
            and ((pair.started and matching(pair.started.record, result, owner) and valid_times(pair.started.record, now))
                or (not pair.started and pair.retiring and result.journal_instance_id == owner)) then
            -- The terminal record remains present as a replay fence even if either
            -- unlink is interrupted. Never discard an outcome before fencing it.
            if not pair.retiring and os.rename(path(lower, "outcome"), path(lower, "retiring")) then
                local new_name = filename(lower, "retiring")
                entries[new_name], entries[last.name] = entries[last.name], nil
                last.name, pair.retiring = new_name, last
            end
            if pair.retiring and (not pair.started or remove(pair.started)) then remove(pair.retiring) end
        end
    end
    return {files = count, bytes = total_bytes}
end

local function ensure_admission(entries, started_bytes)
    local usage = maintain(entries)
    local needed_bytes = started_bytes + max_outcome_bytes
    if usage.files + reserved_outcomes + 2 > max_journal_files
        or usage.bytes + reserved_outcomes * max_outcome_bytes + needed_bytes > max_journal_bytes then
        error("The edit-request journal quota is full of pinned evidence; no edit was dispatched. "
            .. "Recover or forget old requests, then retry.", 0)
    end
end

local function strip_internal(record)
    local public = {}
    for key, value in pairs(record) do public[key] = value end
    for _, field in ipairs(internal_fields) do public[field] = nil end
    return public
end

local function outcome(id, state)
    return {request_id = id, state = state, steps = json.array(), external_effects = json.array()}
end

local function recover(id, start, owner, entries)
    local result = read(id, "outcome", owner, entries) or read(id, "retiring", owner, entries)
    owner = owner or context.instance_id
    check(valid_owner(start, owner) and json.is_object(start.target) and start.target.instance_id == owner,
        "The edit request journal owner is contested.")
    if result then
        check(matching(start, result, owner), "The edit request journal pair is contested. It will not be replayed.")
        return strip_internal(result)
    end
    local active = running[id] and start.session_id == context.session_id
    if owner and owner ~= context.instance_id then
        local manifest = store.manifest(owner)
        active = manifest and manifest.session_id == start.session_id and manifest.heartbeat_unix_ms > 0
            and os.time() * 1000 - manifest.heartbeat_unix_ms < 10000 and store.process_alive(manifest) ~= false
    end
    result = outcome(id, active and "running" or "unknown")
    result.project_id, result.session_id = start.project_id, start.session_id
    result.external_effects = start.external_effects
    if not active then
        result.error = "The bridge recorded dispatch but could not confirm an outcome. This request will not run again."
    end
    return result
end

local function prepare(args)
    check(json.is_array(args.steps) and #args.steps >= 1 and #args.steps <= 32, "Provide 1–32 edit steps.")
    if args.undo_label ~= nil then
        check(type(args.undo_label) == "string" and #args.undo_label <= 1024 and utf8.len(args.undo_label)
            and utf8.len(args.undo_label) >= 1 and utf8.len(args.undo_label) <= 256
            and not args.undo_label:find("[%z\1-\31\127]"), "Invalid edit undo label.")
    end
    local grouped = #args.steps > 1 or args.undo_label ~= nil
    local external = json.array()
    for _, step in ipairs(args.steps) do
        check(json.is_object(step) and json.is_object(step.arguments) and step.arguments.target == nil,
            "Invalid edit step.")
        local supported = grouped_tools[step.tool] or (not grouped and single_tools[step.tool])
        check(supported and step.namespace == supported, "This tool is unavailable in the requested edit mode: "
            .. tostring(step.tool))
        if effects[step.tool] then external = json.array({table.unpack(effects[step.tool])}) end
        if step.tool == "set_transport" and (step.arguments.action == "record" or step.arguments.action == "stop") then
            external[#external + 1] = "file_io"
        end
    end
    return grouped, external
end

local function public_payload(args)
    local steps = json.array()
    for index, step in ipairs(args.steps) do
        steps[index] = {tool = step.tool, arguments = step.arguments}
    end
    return {steps = steps, expected_revision = args.expected_revision, undo_label = args.undo_label}
end

local handlers = {}

function handlers.get_edit_request(args, target)
    context.check_target(target)
    local id = request_id(args.request_id)
    local owner = args.origin_instance_id
    check(owner == nil or type(owner) == "string" and #owner == 32 and owner:match("^[0-9a-f]+$"),
        "Invalid originating REAPER instance ID.")
    local entries = inventory(journal_directory(owner))
    local start = read(id, "started", owner, entries)
    if not start then
        check(not read(id, "outcome", owner, entries) and not read(id, "retiring", owner, entries),
            "The edit request journal is incomplete.")
        return outcome(id, "missing")
    end
    check(not target or not target.project_id or target.project_id == start.project_id,
        "The edit request belongs to a different project.")
    return recover(id, start, owner, entries)
end

local function execute(args, dispatch, project, target, grouped, planned_effects, result)
    local pointer = project.pointer
    common.check_revision(pointer, args.expected_revision, false)
    if grouped then
        check(reaper.GetPlayStateEx(pointer) & 4 == 0, "Stop recording before grouping project edits.")
    end
    local initial_revision = common.project_revision(pointer)
    local failed
    local function run()
        for _, step in ipairs(args.steps) do
            local step_arguments = {}
            for key, value in pairs(step.arguments) do step_arguments[key] = value end
            local row = {tool = step.tool, status = "unknown"}
            result.steps[#result.steps + 1] = row
            local ok, value = pcall(function()
                if step.namespace ~= "midi_json" and step.namespace ~= "legacy" and step.tool ~= "call_api" then
                    common.check_revision(pointer, step_arguments.expected_revision, false)
                end
                result.external_effects = planned_effects
                return dispatch(step, step_arguments, pointer, target)
            end)
            if ok and json.is_object(value) then
                if value.started ~= nil and value.status ~= "ok" then
                    row.result, row.error = value, value.error
                    row.status = value.started and "unknown" or "failed"
                    if value.started == false then result.external_effects = json.array() end
                    failed = row
                    return false
                end
                if value.available == false then result.external_effects = json.array() end
                row.status, row.result = "completed", value
            else
                row.error = ok and "The edit returned an invalid outcome." or context.diagnostic(value)
                row.status = ok and "unknown" or "failed"
                failed = row
                return false
            end
        end
        return true
    end

    if grouped then
        local label = args.undo_label or "MCP: Apply edit request"
        local problem, has_undo
        result.rollback, problem, has_undo = common.group_edit(pointer, label, run)
        if result.rollback == "restored" then
            for _, row in ipairs(result.steps) do
                if row.status == "completed" then row.status, row.result = "rolled_back", nil end
            end
        end
        if problem then result.error = context.diagnostic(problem) end
        if result.rollback == "failed" or result.rollback == "unavailable" then
            result.state = "partial"
            result.error = result.error or "REAPER could not confirm that it restored the edit group."
        elseif failed or problem then
            result.state = "failed"
        else
            result.state = "completed"
            if has_undo then result.undo_label = label end
        end
    else
        run()
        local current = context.project_if_open(project)
        if not failed then
            result.state = "completed"
        elseif failed.status == "unknown" or #result.external_effects > 0
            or not current or common.project_revision(pointer) ~= initial_revision then
            result.state, result.rollback = "partial", "unavailable"
        else
            result.state = "failed"
        end
    end
    if failed and not result.error then result.error = failed.error end
end

function handlers.apply_edit_request(args, target, dispatch)
    context.check_target(target)
    check(target and target.instance_id == context.instance_id, "Supply the originating target.instance_id for an edit request.")
    local id = request_id(args.request_id)
    check(json.is_array(args.steps), "Expected an array of edit steps.")
    local payload = public_payload(args)
    local entries = inventory(directory)
    local original = read(id, "started", nil, entries)
    if original then
        check(same(original.arguments, payload) and same(original.target, target),
            "This edit request ID has already been used with a different payload or target.")
        return recover(id, original, nil, entries)
    end
    check(not read(id, "outcome", nil, entries) and not read(id, "retiring", nil, entries),
        "The edit request journal is incomplete. This request will not be replayed.")
    local prefix = "edit-" .. id:lower() .. "."
    for name in pairs(entries) do
        if name:lower():sub(1, #prefix) == prefix then
            error("The edit request journal has conflicting evidence. This request will not be replayed.", 0)
        end
    end
    local grouped, external = prepare(args)
    local step = args.steps[1]
    if step.tool == "run_action" and context_route(step.arguments.section) then
        check(target.project_id ~= nil,
            "Supply an explicit target.project_id for a section context route.")
    end
    local project_target = target
    if step.tool == "select_project" then
        check(not target.project_id or target.project_id == step.arguments.project_id, "The edit targets a different project.")
        project_target = {instance_id = target.instance_id, project_id = step.arguments.project_id}
    end
    local project = context.target_project(project_target)
    local fixed_target = {instance_id = context.instance_id, project_id = project.id}
    local now = os.time() * 1000
    local started_record = {request_id = id, session_id = context.session_id,
        project_id = project.id, target = target, arguments = payload, external_effects = external,
        journal_version = journal_version, journal_created_unix_ms = now, journal_updated_unix_ms = now,
        journal_instance_id = context.instance_id}
    local encoded_started, started_bytes = pcall(json.encode, started_record)
    check(encoded_started and #started_bytes <= max_journal_file_bytes,
        "The edit request journal exceeds its per-record size limit.")
    ensure_admission(entries, #started_bytes)
    store.private_directory(directory)
    check(store.publish_bytes(path(id, "started"), started_bytes, max_journal_file_bytes, true),
        "Could not publish the edit request before dispatch.")

    local result = outcome(id, "failed")
    result.project_id, result.session_id = project.id, context.session_id
    result.journal_version = journal_version
    result.journal_instance_id = context.instance_id
    result.journal_created_unix_ms = now
    result.journal_updated_unix_ms = now
    running[id:lower()] = true
    reserved_outcomes = reserved_outcomes + 1
    local function run()
        execute(args, dispatch, project, fixed_target, grouped, external, result)
    end
    local section = step.arguments.section
    local ok, problem
    if step.tool == "select_project" or step.tool == "run_action" and section ~= "main" and section ~= 0 then
        ok, problem = pcall(run)
    else
        ok, problem = pcall(context.selected, project, run, false)
    end
    if not ok then
        result.state = #result.steps > 0 and "partial" or "failed"
        result.error = context.diagnostic(problem)
    end
    local revision_ok, revision = pcall(function()
        if context.project_if_open(project) then return common.project_revision(project.pointer) end
    end)
    if revision_ok then result.project_revision = revision end
    result.journal_updated_unix_ms = os.time() * 1000
    local encoded, serialized = pcall(json.encode, result)
    if not encoded or #serialized > max_outcome_bytes then
        for _, row in ipairs(result.steps) do row.result = nil end
        result.state = "unknown"
        result.error = "The edit ran but the full result could not be recorded within the journal size limit."
        encoded, serialized = pcall(json.encode, result)
        if not encoded or #serialized > max_outcome_bytes then
            result.steps = json.array()
            encoded, serialized = pcall(json.encode, result)
        end
    end
    local write_ok, published
    if encoded then
        write_ok, published = pcall(store.publish_bytes, path(id, "outcome"), serialized, max_outcome_bytes, true)
    end
    running[id:lower()] = nil
    reserved_outcomes = reserved_outcomes - 1
    if not write_ok or not published then
        local uncertain = outcome(id, "unknown")
        uncertain.project_id, uncertain.session_id = project.id, context.session_id
        uncertain.external_effects = external
        uncertain.error = "The edit was dispatched, but the bridge could not publish its outcome."
        return uncertain
    end
    return strip_internal(result)
end

local function startup_scan() maintain(inventory(directory)) end
if context.defer_scan then context.defer_scan(startup_scan) else pcall(startup_scan) end

return handlers
