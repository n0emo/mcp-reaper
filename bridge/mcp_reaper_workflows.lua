local json, check, common, runtime = ...
local directory = debug.getinfo(1, "S").source:match("^@(.*[/\\])") or "./"
local tools, item = assert(loadfile(directory .. "mcp_reaper_items.lua"))(json, check, common)
local _, installed_effect = assert(loadfile(directory .. "mcp_reaper_track_fx.lua"))(json, check, common)
for name, handler in pairs(assert(loadfile(directory .. "mcp_reaper_take_fx.lua"))(
    json, check, common, item, installed_effect)) do
    tools[name] = handler
end
for name, handler in pairs(assert(loadfile(directory .. "mcp_reaper_render.lua"))(
    json, check, common, item, runtime)) do
    tools[name] = handler
end

local function is_playing(state)
    return state & 1 ~= 0
end

local function transport(project)
    local state = reaper.GetPlayStateEx(project)
    return {
        state = state, playing = is_playing(state), paused = state & 2 ~= 0, recording = state & 4 ~= 0,
        edit_cursor_seconds = reaper.GetCursorPositionEx(project),
        play_position_seconds = reaper.GetPlayPositionEx(project),
        repeat_enabled = reaper.GetSetRepeatEx(project, -1) == 1,
    }
end

function tools.get_transport(project, args)
    common.check_revision(project, args.expected_revision)
    return item.result(project, {transport = transport(project)})
end

local transport_actions = {play = true, pause = true, stop = true, record = true}

function tools.set_transport(project, args)
    common.check_revision(project, args.expected_revision, true)
    check(args.action or args.position_seconds ~= nil or args.repeat_enabled ~= nil,
        "Expected an action, seek position or repeat state.")
    check(not args.action or transport_actions[args.action], "Unknown transport action.")
    if args.action == "record" and reaper.GetPlayStateEx(project) & 4 == 0 then
        local armed = false
        for index = 0, reaper.CountTracks(project) - 1 do
            if reaper.GetMediaTrackInfo_Value(reaper.GetTrack(project, index), "I_RECARM") == 1 then
                armed = true
                break
            end
        end
        check(armed, "Arm a regular track before starting recording.")
    end
    if args.position_seconds ~= nil then
        item.number(args.position_seconds, -1000000000, 1000000000, "position_seconds")
        reaper.SetEditCurPos2(project, args.position_seconds, args.move_view == true, args.seek_play == true)
    end
    if args.repeat_enabled ~= nil then reaper.GetSetRepeatEx(project, args.repeat_enabled and 1 or 0) end
    local state = reaper.GetPlayStateEx(project)
    if args.action == "play" and not is_playing(state) then
        reaper.OnPlayButtonEx(project)
    elseif args.action == "pause" and is_playing(state) then
        reaper.OnPauseButtonEx(project)
    elseif args.action == "stop" and state ~= 0 then
        reaper.OnStopButtonEx(project)
    elseif args.action == "record" and state & 4 == 0 then
        reaper.Main_OnCommandEx(1013, 0, project)
    end
    common.invalidate_revision()
    return item.result(project, {transport = transport(project)})
end

local function accessor_options(project, args)
    check((args.take_guid ~= nil) ~= (args.track_guid ~= nil), "Provide one track or take GUID.")
    if args.take_guid then
        local take = item.resolve_take(project, args.take_guid)
        check(not reaper.TakeIsMIDI(take) and reaper.GetMediaItemTake_Source(take),
            "An audio accessor requires a sampled-audio take.")
        return reaper.CreateTakeAudioAccessor, take, "take"
    end
    return reaper.CreateTrackAudioAccessor, item.track(project, args.track_guid), "track"
end

local function accessor_bounds(accessor)
    local start = reaper.GetAudioAccessorStartTime(accessor)
    local finish = reaper.GetAudioAccessorEndTime(accessor)
    check(common.finite(start) and common.finite(finish) and finish >= start,
        "REAPER did not return valid audio accessor bounds.")
    return start, finish
end

local function with_accessor(project, args, operation)
    local create, target, kind = accessor_options(project, args)
    local accessor = create(target)
    check(accessor, "REAPER could not create the audio accessor.")
    local ok, result = pcall(operation, accessor, kind)
    reaper.DestroyAudioAccessor(accessor)
    if not ok then error(result, 0) end
    return result
end

function tools.get_audio_bounds(project, args)
    common.check_revision(project, args.expected_revision)
    return with_accessor(project, args, function(accessor, kind)
        local start, finish = accessor_bounds(accessor)
        return item.result(project, {kind = kind, start_seconds = start, end_seconds = finish})
    end)
end

local function validate_samples(args)
    check(common.integer(args.sample_rate, 8000, 192000), "sample_rate must be an integer from 8000 to 192000 Hz.")
    check(common.integer(args.channels, 1, 8), "channels must be an integer from 1 to 8.")
end

local function sample_block(accessor, buffer, start, frames, rate, channels)
    buffer.clear()
    local status = reaper.GetAudioAccessorSamples(accessor, rate, channels, start, frames, buffer)
    check(status == 0 or status == 1, "REAPER could not read audio accessor samples.")
    return buffer.table(1, frames * channels), status == 1
end

function tools.read_audio_samples(project, args)
    common.check_revision(project, args.expected_revision)
    validate_samples(args)
    check(common.integer(args.frames, 1, 512), "frames must be an integer from 1 to 512.")
    return with_accessor(project, args, function(accessor, kind)
        local start, finish = accessor_bounds(accessor)
        local position = item.number(args.start_seconds, start, finish, "start_seconds")
        check(position + args.frames / args.sample_rate <= finish + 1e-8, "Requested samples extend past the accessor.")
        local buffer = reaper.new_array(args.frames * args.channels)
        local samples, has_audio = (runtime.on_main or function(fn) return fn() end)(function()
            return sample_block(accessor, buffer, position, args.frames, args.sample_rate, args.channels)
        end)
        for _, value in ipairs(samples) do check(common.finite(value), "Audio accessor returned a non-finite sample.") end
        return item.result(project, {kind = kind, start_seconds = position, frames = args.frames, samples = json.array(samples),
            sample_rate = args.sample_rate, channels = args.channels, has_audio = has_audio})
    end)
end

function tools.start_audio_analysis(project, args)
    common.check_revision(project, args.expected_revision)
    validate_samples(args)
    local bins = args.bins or 128
    check(common.integer(bins, 1, 256), "bins must be an integer from 1 to 256.")
    accessor_options(project, args)
    local revision = common.project_revision(project)
    return runtime.start_native_job(project, {deadline_seconds = args.deadline_seconds, read_only = true}, function(mcp)
        common.check_revision(project, revision, true)
        local accessor, kind, first, last = mcp.main(function()
            local create, target, target_kind = accessor_options(project, args)
            local created = create(target)
            check(created, "REAPER could not create the audio accessor.")
            mcp.finally(function() reaper.DestroyAudioAccessor(created) end)
            local begin_time, end_time = accessor_bounds(created)
            return created, target_kind, begin_time, end_time
        end)
        local start = args.start_seconds == nil and first or item.number(args.start_seconds, first, last, "start_seconds")
        local finish = args.end_seconds == nil and last or item.number(args.end_seconds, start, last, "end_seconds")
        local rate, channels = args.sample_rate, args.channels
        local frames = math.floor((finish - start) * rate + 1e-8)
        check(frames >= 1 and frames * channels <= 8000000, "Analysis requires 1 to 8,000,000 interleaved samples.")
        bins = math.min(bins, frames)
        local metrics, waveform = {}, {}
        for channel = 1, channels do
            metrics[channel] = {peak = 0, sum_square = 0, sum = 0, clipped_samples = 0}
            waveform[channel] = {}
            for bin = 1, bins do waveform[channel][bin] = {minimum = math.huge, maximum = -math.huge} end
        end
        local block_frames, processed, audio_blocks = math.min(4096, math.floor(8192 / channels)), 0, 0
        local buffer = mcp.main(function() return reaper.new_array(math.min(frames, block_frames) * channels) end)
        while processed < frames do
            local count = math.min(block_frames, frames - processed)
            local samples, has_audio = mcp.main(function()
                common.check_revision(project, revision, true)
                check(not reaper.AudioAccessorStateChanged(accessor), "Audio accessor state changed during analysis.")
                return sample_block(accessor, buffer, start + processed / rate, count, rate, channels)
            end)
            if has_audio then audio_blocks = audio_blocks + 1 end
            for index = 0, count - 1 do
                local bin = math.floor((processed + index) * bins / frames) + 1
                for channel = 1, channels do
                    local sample = samples[index * channels + channel]
                    check(common.finite(sample), "Audio accessor returned a non-finite sample.")
                    local measure, span = metrics[channel], waveform[channel][bin]
                    local amplitude = math.abs(sample)
                    measure.peak = math.max(measure.peak, amplitude)
                    measure.sum_square = measure.sum_square + sample * sample
                    measure.sum = measure.sum + sample
                    if amplitude >= 1 then measure.clipped_samples = measure.clipped_samples + 1 end
                    span.minimum = math.min(span.minimum, sample)
                    span.maximum = math.max(span.maximum, sample)
                end
            end
            processed = processed + count
            if processed < frames then mcp.progress(processed / frames, "Reading pre-FX audio") end
        end
        for _, measure in ipairs(metrics) do
            measure.rms = math.sqrt(measure.sum_square / frames)
            measure.dc_offset = measure.sum / frames
            measure.sum_square, measure.sum = nil, nil
        end
        local waveform_bytes = {}
        for channel = 1, channels do
            local spans = {}
            for index, span in ipairs(waveform[channel]) do
                spans[index] = string.pack("<ff", span.minimum, span.maximum)
            end
            waveform_bytes[channel] = table.concat(spans)
        end
        return {kind = kind, revision = revision, start_seconds = start, end_seconds = start + frames / rate,
            sample_rate = rate, channels = channels, frames = frames, bins = bins, audio_blocks = audio_blocks,
            metrics = metrics, waveform_f32le = waveform_bytes, signal_stage = "pre_fx"}
    end)
end

local function arrange(project)
    local start, finish = reaper.GetSet_ArrangeView2(project, false, 0, 0, 0, 0)
    return {start_seconds = start, end_seconds = finish}
end

local function midi_editor(project)
    local editor = reaper.MIDIEditor_GetActive()
    local take = editor and reaper.MIDIEditor_GetTake(editor)
    if take and reaper.ValidatePtr2(project, take, "MediaItem_Take*") then return editor, take end
end

local sections = {main = 0, midi_editor = 32060, midi_event_list = 32061, media_explorer = 32063}
local main_interactions = {
    [40022] = "opens_dialog", -- File: Save project as...
    [40025] = "opens_dialog", -- File: Open project
    [2000] = "prompts_for_input", -- Action: Prompt to continue (only valid within custom actions)
}
local max_context_cache = 256
local context_by_key, context_by_token, context_order = {}, {}, {}

local function action_section(value)
    local id = sections[value] or value
    check(common.integer(id, 0, 0xffff), "Unknown action section.")
    local section = reaper.SectionFromUniqueID(id)
    check(section, "REAPER did not expose the requested action section.")
    return id, section
end

-- Retain the shipped docked Media Explorer route. The window is identified only
-- through this process's main window, the localised dock child and its Explorer
-- content child. New floating/duplicate windows are never matched by title.
local function media_explorer(project)
    if reaper.EnumProjects(-1) ~= project then return nil, "inactive_project" end
    if not reaper.JS_Window_FindChild or not reaper.JS_Window_FindChildByID
        or not reaper.JS_Window_IsWindow or not reaper.JS_Window_IsVisible
        or not reaper.JS_Window_OnCommand then return nil, "missing_provider" end
    local main = reaper.GetMainHwnd()
    if not main then return nil, "context_closed" end
    local title = reaper.LocalizeString("Media Explorer", "common", 0)
    local window = reaper.JS_Window_FindChild(main, title, true)
    if not window or not reaper.JS_Window_IsWindow(window) or not reaper.JS_Window_IsVisible(window)
        or not reaper.JS_Window_FindChildByID(window, 1001) then return nil, "context_closed" end
    if reaper.JS_Window_GetParent then
        local parent = window
        for _ = 1, 32 do
            parent = reaper.JS_Window_GetParent(parent)
            if parent == main then return window end
            if not parent then break end
        end
        return nil, "ambiguous_owner"
    end
    return window
end

local alternate_main = {route = "alternate_main", owner_kind = "alternate_main",
    reason = "unqualified_route", baseline = false}
local routes = {
    [0] = {route = "main", owner_kind = "other_section", baseline = true},
    [32060] = {route = "midi_editor", owner_kind = "other_section", baseline = true},
    [32061] = {route = "midi_editor", owner_kind = "other_section", baseline = true},
    [32063] = {route = "media_explorer", owner_kind = "floating_media_explorer", baseline = true},
    [32062] = {route = "inline_midi", owner_kind = "inline_midi", reason = "unqualified_route",
        baseline = false, requires_target = true},
    [32065] = {route = "crossfade", owner_kind = "crossfade", reason = "unqualified_route",
        baseline = false, requires_target = true},
}
for id = 1, 16 do routes[id] = alternate_main end
routes[100] = alternate_main

local function route_for(section_id)
    return routes[section_id] or {route = "unsupported", owner_kind = "other_section",
        reason = "unsupported_context", baseline = false, requires_target = true}
end

local function remove_context(key)
    local record = context_by_key[key]
    if not record then return end
    context_by_key[key], context_by_token[record.token] = nil, nil
    for index = #context_order, 1, -1 do
        if context_order[index] == key then table.remove(context_order, index) end
    end
end

local function store_context(key, record)
    remove_context(key)
    if #context_order >= max_context_cache then remove_context(table.remove(context_order, 1)) end
    context_by_key[key], context_by_token[record.token] = record, record
    context_order[#context_order + 1] = key
    return record
end

local function observe_context(key, signature, base)
    local record = context_by_key[key]
    if record and record.signature ~= signature then
        remove_context(key)
        record = nil
    end
    if not record then
        local token
        repeat
            token = "ctx-" .. reaper.genGuid():lower():gsub("[^0-9a-f]", "")
        until not context_by_token[token]
        record = {token = token, signature = signature}
        for field, value in pairs(base) do record[field] = value end
        store_context(key, record)
    end
    return record
end

local function owner_signature(observed)
    local owner = observed and observed.owner
    if observed and observed.signature then return observed.signature end
    if type(owner) == "string" then return owner end
    if type(owner) == "table" then
        local keys = {}
        for key in pairs(owner) do
            local kind = type(owner[key])
            if type(key) == "string" and (kind == "string" or kind == "number" or kind == "boolean") then
                keys[#keys + 1] = key
            end
        end
        table.sort(keys)
        local parts = {}
        for _, key in ipairs(keys) do parts[#parts + 1] = key .. "=" .. tostring(owner[key]) end
        return table.concat(parts, ";")
    end
    return tostring(owner)
end

local function context_scope(project, section_id, command)
    return {instance_id = runtime.instance_id, session_id = runtime.session_id,
        project_id = runtime.project_id(project), section_id = section_id, command_id = command}
end

local function context_key(scope, expected_take, route)
    return table.concat({scope.instance_id, scope.session_id, scope.project_id, scope.section_id,
        scope.command_id, expected_take or "", route}, ":")
end

local function unavailable_context(scope, definition, reason)
    return {state = "unavailable", context_revision = json.null,
        reason = reason or definition.reason or "unsupported_context",
        owner_kind = definition.owner_kind, scope = scope}
end

local function probe_context(project, args, section_id, command, definition, expected_take)
    local scope = context_scope(project, section_id, command)
    if definition.baseline or not definition.probe then
        return unavailable_context(scope, definition, definition.reason or "unqualified_route")
    end
    local observed
    if definition.probe then observed = definition.probe(project, section_id, command, args) end
    if not observed or not observed.ready then
        return unavailable_context(scope, definition, observed and observed.reason or definition.reason)
    end
    local signature = owner_signature(observed)
    local record = observe_context(context_key(scope, expected_take, definition.route), signature, {
        instance_id = scope.instance_id, session_id = scope.session_id, project_id = scope.project_id,
        section_id = section_id, command_id = command, expected_take = expected_take,
        route = definition.route, owner_kind = definition.owner_kind,
    })
    return {state = "ready", context_revision = record.token, reason = json.null,
        owner_kind = definition.owner_kind, scope = scope}, observed.window, observed
end

local function require_context(project, args, section_id, command, definition, expected_take)
    local token = args.expected_context_revision
    check(type(token) == "string" and #token >= 1 and #token <= 512,
        "Dispatching this action context requires the expected_context_revision from get_action_state.")
    local record = context_by_token[token]
    check(record, "The action context revision is unknown, expired or stale. Read get_action_state again.")
    local scope = context_scope(project, section_id, command)
    check(record.instance_id == scope.instance_id and record.session_id == scope.session_id
        and record.project_id == scope.project_id and record.section_id == section_id
        and record.command_id == command and record.route == definition.route
        and record.expected_take == expected_take,
        "The action context revision belongs to a different instance, session, project, section or command.")
    local observed = definition.probe and definition.probe(project, section_id, command, args)
    check(observed and observed.ready, "The action context is no longer available: "
        .. tostring(observed and observed.reason or definition.reason or "unsupported_context"))
    check(owner_signature(observed) == record.signature,
        "The action context owner, mode or target changed. Read get_action_state again.")
    return observed
end

-- A qualified route is installed only by the parent after native evidence. The
-- shipped table above deliberately has no dispatch primitive for new sections.
function tools.install_context_route(section_id, definition)
    check(common.integer(section_id, 0, 0xffff), "Invalid context section ID.")
    check(type(definition) == "table" and type(definition.route) == "string"
        and type(definition.owner_kind) == "string" and type(definition.probe) == "function"
        and type(definition.dispatch) == "function" and definition.baseline ~= true,
        "A qualified context route requires a probe, dispatcher and owner kind.")
    routes[section_id] = definition
    return true
end

local function action(project, args)
    local section_id, section = action_section(args.section)
    local command = args.command
    if type(command) == "string" then
        item.text(command, 1024, "named action")
        check(command:match("^_[%a%d_]+$"), "Named actions must start with an underscore.")
        command = reaper.NamedCommandLookup(command)
    end
    check(common.integer(command, 1, 2147483647), "The action command was not found.")
    local name = reaper.kbd_getTextFromCmd(command, section)
    check(name and name ~= "", "The command was not found in the requested action section.")
    local definition = route_for(section_id)
    local expected = args.expected_take_guid and common.guid(args.expected_take_guid)
    local route, context_window, context, observed
    if definition.baseline then
        route = definition.route
        if route == "midi_editor" then
            local editor, take = midi_editor(project)
            if editor and reaper.MIDIEditor_GetMode(editor) == (section_id == 32060 and 0 or 1) then
                local matches = not expected
                if expected then
                    local ok, resolved = pcall(item.resolve_take, project, expected)
                    matches = ok and resolved == take and item.take_guid(take) == expected
                end
                if matches then context_window = editor end
            end
        elseif route == "media_explorer" then
            context_window = media_explorer(project)
        end
    else
        check(not expected or definition.route ~= "unsupported",
            "expected_take_guid is only used by a take-specific action context.")
        if args._context_pinned == false then
            context = unavailable_context(context_scope(project, section_id, command), definition,
                "unsupported_context")
            route = "unsupported"
        else
            context, context_window, observed = probe_context(project, args, section_id, command, definition, expected)
            route = context.state == "ready" and definition.route or "unsupported"
        end
    end
    local interaction = section_id == 0 and main_interactions[command] or "unknown"
    local entry = {command = command, section = args.section, section_id = section_id,
        name = common.utf8_string(name), toggle_state = reaper.GetToggleCommandStateEx(section_id, command),
        dispatch_route = route, interaction = interaction,
        available_context = definition.baseline
            and (route == "main" and interaction ~= "prompts_for_input" or context_window ~= nil)
            or context ~= nil and context.state == "ready"}
    if context then entry.context = context end
    return entry, context_window, context, expected
end

function tools.get_ui_state(project, args)
    common.check_revision(project, args.expected_revision)
    local editor, take = midi_editor(project)
    local x, y = reaper.GetMousePosition()
    local mixer = reaper.GetToggleCommandStateEx(0, 40078)
    return item.result(project, {
        arrange = arrange(project), cursor_context = reaper.GetCursorContext2(true), mouse_x = x, mouse_y = y,
        selected_track_count = reaper.CountSelectedTracks2(project, true),
        selected_item_count = reaper.CountSelectedMediaItems(project), mixer_visible = mixer == 1,
        main_window_available = reaper.GetMainHwnd() ~= nil,
        midi_editor = editor and {mode = reaper.MIDIEditor_GetMode(editor), take_guid = item.take_guid(take)},
    })
end

function tools.set_arrange_view(project, args)
    common.check_revision(project, args.expected_revision, true)
    local start = item.number(args.start_seconds, -1000000000, 1000000000, "start_seconds")
    local finish = item.number(args.end_seconds, start, 1000000000, "end_seconds")
    check(finish > start, "The arrange view end must be after the start.")
    reaper.GetSet_ArrangeView2(project, true, 0, 0, start, finish)
    return item.result(project, {arrange = arrange(project)})
end

function tools.get_action_state(project, args)
    common.check_revision(project, args.expected_revision)
    return item.result(project, {action = action(project, args)})
end

function tools.run_action(project, args)
    common.check_revision(project, args.expected_revision, true)
    local entry, window, context, expected = action(project, args)
    local original_project = runtime.project_id(project)
    local definition = route_for(entry.section_id)
    if definition.baseline then
        if entry.dispatch_route == "main" then
            check(entry.available_context, "This prompt runs inside a custom action.")
            reaper.Main_OnCommandEx(entry.command, 0, project)
        elseif entry.dispatch_route == "midi_editor" then
            check(window, "Open the matching MIDI editor mode and take in the target project first.")
            check(reaper.MIDIEditor_OnCommand(window, entry.command), "REAPER did not dispatch the MIDI editor action.")
        elseif entry.dispatch_route == "media_explorer" then
            check(window, "Dock and show Media Explorer in the active target project and install js_ReaScriptAPI.")
            check(reaper.JS_Window_OnCommand(window, entry.command), "REAPER did not dispatch the Media Explorer action.")
        else
            error("The bridge has no dispatch route for this action section.", 0)
        end
    else
        check(entry.available_context and context and context.state == "ready",
            "The bridge has no qualified dispatch route for this action section: "
                .. tostring(context and context.reason or definition.reason or "unsupported_context"))
        local observed = require_context(project, args, entry.section_id, entry.command, definition, expected)
        check(definition.dispatch(project, entry.command, observed.window, observed),
            "REAPER did not accept the qualified section dispatch.")
    end
    common.invalidate_revision()
    local open, current = pcall(runtime.project_id, project)
    local result = {action = entry, dispatched = true, project_open = open and current == original_project}
    if result.project_open then return item.result(project, result) end
    return result
end

function tools.open_midi_editor(project, args)
    common.check_revision(project, args.expected_revision, true)
    local take, object = item.resolve_take(project, args.take_guid)
    check(reaper.TakeIsMIDI(take) and take == reaper.GetActiveTake(object),
        "The take must be the item's active MIDI take.")
    local previous = {}
    local selected_count = reaper.CountSelectedMediaItems(project)
    for index = 0, selected_count - 1 do previous[#previous + 1] = reaper.GetSelectedMediaItem(project, index) end
    reaper.SelectAllMediaItems(project, false)
    reaper.SetMediaItemSelected(object, true)
    reaper.Main_OnCommandEx(40153, 0, project)
    local editor, opened = midi_editor(project)
    if opened ~= take then
        reaper.SetMediaItemSelected(object, false)
        for _, selected in ipairs(previous) do reaper.SetMediaItemSelected(selected, true) end
        reaper.UpdateArrange()
        error("REAPER did not focus the requested take in its MIDI editor.", 0)
    end
    reaper.UpdateArrange()
    common.invalidate_revision()
    return item.result(project, {midi_editor = {mode = reaper.MIDIEditor_GetMode(editor), take_guid = item.take_guid(take)}})
end

return tools
