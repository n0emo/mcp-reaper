local json, check, common, context = ...
local store = context.store
local separator = package.config:sub(1, 1)
local directory = store.directory .. separator .. "edit-requests"
local running, directory_ready = {}, false
local max_outcome_bytes = 1536 * 1024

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

local function request_id(value)
    check(type(value) == "string" and #value <= 128 and value:match("^[A-Za-z0-9_-]+$"), "Invalid edit request ID.")
    return value
end

local function path(id, phase, owner)
    -- Use the same collision rules on systems with case-insensitive filesystems.
    local parent = owner and (store.instances_directory .. separator .. owner .. separator .. "edit-requests") or directory
    return parent .. separator .. "edit-" .. id:lower() .. "." .. phase .. ".json"
end

local function read(id, phase, owner)
    local name = path(id, phase, owner)
    local record = store.read_record(name)
    if record then
        check(record.request_id == id, "This edit request ID collides with another ID; use its original spelling.")
        return record
    end
    local file, _, code = io.open(name, "rb")
    if file then file:close() end
    check(not file and code == 2, "Could not read the edit request journal. It will not be replayed.")
end

local function same(left, right)
    if left == right then return true end
    if type(left) ~= "table" or type(right) ~= "table" or left == json.null or right == json.null
        or json.is_array(left) ~= json.is_array(right) then return false end
    for key, value in pairs(left) do if not same(value, right[key]) then return false end end
    for key in pairs(right) do if left[key] == nil then return false end end
    return true
end

local function outcome(id, state)
    return {request_id = id, state = state, steps = json.array(), external_effects = json.array()}
end

local function recover(id, start, owner)
    local result = read(id, "outcome", owner)
    if result then return result end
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
    local start = read(id, "started", owner)
    if not start then
        check(not read(id, "outcome", owner), "The edit request journal is incomplete.")
        return outcome(id, "missing")
    end
    check(not target or not target.project_id or target.project_id == start.project_id,
        "The edit request belongs to a different project.")
    return recover(id, start, owner)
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
    local original = read(id, "started")
    if original then
        check(same(original.arguments, payload) and same(original.target, target),
            "This edit request ID has already been used with a different payload or target.")
        return recover(id, original)
    end
    check(not read(id, "outcome"), "The edit request journal is incomplete. This request will not be replayed.")
    local grouped, external = prepare(args)
    local step = args.steps[1]
    local project_target = target
    if step.tool == "select_project" then
        check(not target.project_id or target.project_id == step.arguments.project_id, "The edit targets a different project.")
        project_target = {instance_id = target.instance_id, project_id = step.arguments.project_id}
    end
    local project = context.target_project(project_target)
    local fixed_target = {instance_id = context.instance_id, project_id = project.id}
    if not directory_ready then
        store.private_directory(directory)
        directory_ready = true
    end
    check(store.publish_record(path(id, "started"), {request_id = id, session_id = context.session_id,
        project_id = project.id, target = target, arguments = payload, external_effects = external}),
        "Could not publish the edit request before dispatch.")

    local result = outcome(id, "failed")
    result.project_id, result.session_id = project.id, context.session_id
    running[id] = true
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
    running[id] = nil
    if not ok then
        result.state = #result.steps > 0 and "partial" or "failed"
        result.error = context.diagnostic(problem)
    end
    if context.project_if_open(project) then result.project_revision = common.project_revision(project.pointer) end
    local encoded, serialized = pcall(json.encode, result)
    if not encoded or #serialized > max_outcome_bytes then
        for _, row in ipairs(result.steps) do row.result = nil end
        result.state = "unknown"
        result.error = "The edit ran but the full result could not be recorded within the journal size limit."
    end
    if not store.publish_record(path(id, "outcome"), result) then
        local uncertain = outcome(id, "unknown")
        uncertain.project_id, uncertain.session_id = project.id, context.session_id
        uncertain.external_effects = external
        uncertain.error = "The edit was dispatched, but the bridge could not publish its outcome."
        return uncertain
    end
    return result
end

return handlers
