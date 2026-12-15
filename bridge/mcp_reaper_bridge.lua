local separator = package.config:sub(1, 1)
local directory = os.getenv("MCP_REAPER_BRIDGE_DIR")
if not directory or directory == "" then
    local home_variable = separator == "\\" and "USERPROFILE" or "HOME"
    local home = os.getenv(home_variable)
    if not home or home == "" then
        reaper.ShowConsoleMsg("mcp-reaper: set MCP_REAPER_BRIDGE_DIR or " .. home_variable .. "\n")
        return
    end
    directory = home .. separator .. ".mcp-reaper" .. separator .. "bridge"
end

local startup_trace_path = os.getenv("MCP_REAPER_STARTUP_TRACE")
local startup_trace_start, startup_trace_events, startup_trace_flushed
if startup_trace_path and startup_trace_path ~= "" then
    startup_trace_start = reaper.time_precise()
    startup_trace_events = {}
end
local function trace_event(event, detail)
    if not startup_trace_events or #startup_trace_events >= 64 then return end
    startup_trace_events[#startup_trace_events + 1] = {
        event = event,
        elapsed_us = math.max(0, math.floor((reaper.time_precise() - startup_trace_start) * 1e6 + 0.5)),
        detail = detail,
    }
end
trace_event("bridge_entry")

local max_legacy_request_bytes = 256 * 1024
local max_request_bytes = 1024 * 1024
local max_notes = 1024
-- Poll every POSIX defer turn. A time gate can skip an entire host turn.
local next_windows_poll = 0
local max_scan_entries = 64
local disk_queue, volatile_queue
local volatile_first = false
local requests_closed = false

local function normalized_path(path)
    local windows = separator == "\\"
    local drive = ""
    if windows then
        path = path:gsub("\\", "/"):lower()
        drive = path:match("^(%a:)") or ""
        path = path:sub(#drive + 1)
    end
    local prefix = drive
    if path:sub(1, 1) == "/" then
        prefix = prefix .. ((windows and path:sub(1, 2) == "//") and "//" or "/")
    end
    local parts = {}
    for part in path:gmatch("[^/]+") do
        if part ~= "." then parts[#parts + 1] = part end
    end
    return prefix .. table.concat(parts, "/")
end

-- A newer copy of this bridge can take over the same spool within this REAPER session.
local owner_section = "mcp-reaper-bridge"
local owner_key = "spool:" .. normalized_path(directory)
local owner = reaper.genGuid()
if reaper.set_action_options then reaper.set_action_options(3) end
reaper.SetExtState(owner_section, owner_key, owner, false)

local runtime
local function owns_spool()
    if reaper.GetExtState(owner_section, owner_key) ~= owner then return false end
    -- The spool owner key stops superseded bridge *copies*. The session
    -- generation key additionally stops every older Lua runtime in this REAPER
    -- process immediately after a reload, before any native admission or
    -- filesystem ownership probe.
    if runtime and runtime.generation_current and not runtime.generation_current() then return false end
    return true
end

local function check(condition, message)
    if not condition then
        error(message, 0)
    end
end

local function json_string(value)
    local escaped = value:gsub('[%z\1-\31\\"]', function(byte)
        if byte == '\\' or byte == '"' then
            return '\\' .. byte
        end
        return string.format("\\u%04x", byte:byte())
    end)
    return '"' .. escaped .. '"'
end

local function json_number(value)
    return (string.format("%.17g", value):gsub(",", "."))
end

local function finite(value)
    return value and value == value and math.abs(value) < math.huge
end

local function read_number(value)
    if value and value:match("^[%d.e+%-]+$") then
        local number = tonumber(value)
        if finite(number) then
            return number
        end
    end
end

local guid_pattern = "^{" .. ("%x"):rep(8) .. ("%-" .. ("%x"):rep(4)):rep(3)
    .. "%-" .. ("%x"):rep(12) .. "}$"

local function checked_guid(guid)
    check(guid and guid:match(guid_pattern), "Expected a REAPER GUID enclosed in braces.")
    return guid:upper()
end

local function item_guid(item)
    local ok, guid = reaper.GetSetMediaItemInfo_String(item, "GUID", "", false)
    return ok and guid or nil
end

local function inspect_tracks()
    local tracks = {}
    for index = 1, reaper.CountTracks(0) do
        local track = reaper.GetTrack(0, index - 1)
        local _, name = reaper.GetTrackName(track)
        local guid = reaper.GetTrackGUID(track)
        tracks[#tracks + 1] = string.format(
            '{"track_guid":%s,"name":%s,"index":%d}',
            json_string(guid), json_string(name), index
        )
    end
    return '{"tracks":[' .. table.concat(tracks, ",") .. ']}'
end

local function find_track(guid)
    local found
    local master_guid = reaper.GetTrackGUID(reaper.GetMasterTrack(0)):upper()
    for index = 0, reaper.CountTracks(0) - 1 do
        local track = reaper.GetTrack(0, index)
        if reaper.GetTrackGUID(track):upper() == guid then
            check(not found and master_guid ~= guid, "Track GUID is ambiguous in the active project.")
            found = track
        end
    end
    check(found, "Track GUID was not found in the active project.")
    return found
end

local function find_item(guid)
    local found, found_guid
    for index = 0, reaper.CountMediaItems(0) - 1 do
        local item = reaper.GetMediaItem(0, index)
        local candidate = item_guid(item)
        if candidate and candidate:upper() == guid then
            check(not found, "Item GUID is ambiguous in the active project.")
            found, found_guid = item, candidate
        end
    end
    check(found, "Item GUID was not found in the active project.")
    return found, found_guid
end

local track_common

local function edit(description, operation, rollback)
    if track_common and track_common.in_edit_group() then
        return track_common.edit(track_common.active_project(), description, operation, rollback)
    end
    reaper.Undo_OnStateChangeEx2(0, "Prior project changes", -1, -1)
    reaper.Undo_BeginBlock2(0)
    local ok, result = pcall(operation)
    local restored = true
    if not ok then
        restored = pcall(rollback)
    end
    reaper.Undo_EndBlock2(0, description, (ok or not restored) and -1 or 0)
    if not restored then
        error(tostring(result) .. " REAPER could not restore the original state. Use Undo.", 0)
    end
    if not ok then
        error(result, 0)
    end
    reaper.UpdateArrange()
    return result
end

local function create_midi_item(data)
    local guid_text, start_text, length_text = data:match("^([^\t\n]+)\t([^\t\n]+)\t([^\t\n]+)\n$")
    local guid = checked_guid(guid_text)
    local start, length = read_number(start_text), read_number(length_text)
    check(start and start >= 0 and length and length > 0, "Invalid MIDI item start or length.")
    local finish = start + length
    check(finite(finish) and finish > start, "The MIDI item end must be finite and after its start.")
    local track = find_track(guid)
    local item

    return edit("MCP: Create MIDI item", function()
        item = reaper.CreateNewMIDIItemInProj(track, start, finish, false)
        check(item, "REAPER could not create the MIDI item.")
        -- Include the new item in a native Undo block that also changes track metadata.
        reaper.MarkTrackItemsDirty(track, item)
        local created_guid = item_guid(item)
        check(created_guid, "REAPER did not return the new item GUID.")
        return string.format(
            '{"item_guid":%s,"track_guid":%s,"start_seconds":%s,"length_seconds":%s}',
            json_string(created_guid), json_string(reaper.GetTrackGUID(track)),
            json_number(reaper.GetMediaItemInfo_Value(item, "D_POSITION")),
            json_number(reaper.GetMediaItemInfo_Value(item, "D_LENGTH"))
        )
    end, function()
        if item then
            check(reaper.DeleteTrackMediaItem(track, item), "Could not remove the incomplete item.")
        end
    end)
end

local function integer_in(value, minimum, maximum)
    return value and value % 1 == 0 and value >= minimum and value <= maximum
end

local function parse_notes(data, take, item_start, item_end)
    local notes = {}
    local remaining = data
    local first_tick = math.ceil(reaper.MIDI_GetPPQPosFromProjQN(take, item_start) - 1e-8)
    local last_tick = math.floor(reaper.MIDI_GetPPQPosFromProjQN(take, item_end) + 1e-8)
    while remaining ~= "" do
        check(#notes < max_notes, "Too many MIDI notes in one request.")
        local ending = remaining:find("\n", 1, true)
        check(ending, "Invalid MIDI note row.")
        local row
        row, remaining = remaining:sub(1, ending - 1), remaining:sub(ending + 1)
        local pitch_text, velocity_text, channel_text, start_text, duration_text =
            row:match("^([^\t]+)\t([^\t]+)\t([^\t]+)\t([^\t]+)\t([^\t]+)$")
        local pitch, velocity, channel = read_number(pitch_text), read_number(velocity_text), read_number(channel_text)
        local start, duration = read_number(start_text), read_number(duration_text)
        local label = "Note " .. (#notes + 1) .. ": "
        check(integer_in(pitch, 0, 127) and integer_in(velocity, 1, 127) and integer_in(channel, 1, 16),
            label .. "pitch, velocity or channel is out of range.")
        check(start and start >= 0 and duration and duration > 0, label .. "invalid start or duration.")
        local start_beat, end_beat = item_start + start, item_start + start + duration
        check(finite(end_beat) and end_beat <= item_end + 1e-9, label .. "outside the MIDI item.")
        local start_ppq = reaper.MIDI_GetPPQPosFromProjQN(take, start_beat)
        local end_ppq = reaper.MIDI_GetPPQPosFromProjQN(take, end_beat)
        check(finite(start_ppq) and finite(end_ppq), label .. "invalid MIDI tick position.")
        local start_tick = math.max(first_tick, math.floor(start_ppq + 0.5))
        local end_tick = math.min(last_tick, math.floor(end_ppq + 0.5))
        check(end_tick > start_tick and end_ppq - start_ppq >= 1 - 1e-8,
            label .. "the duration must be at least one MIDI tick within the item.")
        notes[#notes + 1] = { start_tick, end_tick, channel - 1, pitch, velocity }
    end
    check(#notes > 0, "Expected at least one MIDI note.")
    return notes
end

local function create_midi_notes(data)
    local guid_text, rows = data:match("^([^\n]+)\n(.*)$")
    local item, guid = find_item(checked_guid(guid_text))
    local take = reaper.GetActiveTake(item)
    check(take and reaper.TakeIsMIDI(take), "The item's active take must be MIDI.")
    local position = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
    local length = reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
    local item_start = reaper.TimeMap2_timeToQN(0, position)
    local item_end = reaper.TimeMap2_timeToQN(0, position + length)
    local notes = parse_notes(rows, take, item_start, item_end)
    local saved, original = reaper.MIDI_GetAllEvts(take, "")
    check(saved, "REAPER could not snapshot the original MIDI events.")

    return edit("MCP: Create MIDI notes", function()
        for index, note in ipairs(notes) do
            local start_tick, end_tick, channel, pitch, velocity = table.unpack(note)
            check(reaper.MIDI_InsertNote(take, false, false, start_tick, end_tick, channel, pitch, velocity, true),
                "REAPER could not insert note " .. index .. ".")
        end
        reaper.MIDI_Sort(take)
        return string.format('{"item_guid":%s,"inserted_count":%d}', json_string(guid), #notes)
    end, function()
        check(reaper.MIDI_SetAllEvts(take, original), "Could not restore the original MIDI events.")
    end)
end

local bridge_source = debug.getinfo(1, "S").source
local source_directory = bridge_source:match("^@(.*[/\\])") or "." .. separator
local root_directory = directory
local midi
local track_tools, track_json, execution_tools
local workflow_tools, timeline_tools

local function ensure_track_runtime()
    if not track_common then
        track_json = dofile(source_directory .. "mcp_reaper_json.lua")
        track_common = assert(loadfile(source_directory .. "mcp_reaper_track_common.lua"))(
            track_json, check, guid_pattern)
    end
    if not runtime then
        runtime = assert(loadfile(source_directory .. "mcp_reaper_runtime.lua"))(
            track_json, check, track_common, root_directory, source_directory)
        directory = runtime.directory
        trace_event("runtime_loaded")
    end
end

local function handle_midi(data)
    ensure_track_runtime()
    if not midi then
        local load_midi = assert(loadfile(source_directory .. "mcp_reaper_midi.lua"))
        midi = load_midi(track_json, check, guid_pattern, item_guid, track_common)
    end
    local request = track_json.decode(data)
    local target = request.target
    request.target = nil
    return runtime.with_target(target, function() return midi(track_json.encode(request)) end)
end

local function read_envelope(data)
    local request = track_json.decode(data)
    check(track_json.is_object(request) and type(request.tool) == "string"
        and track_json.is_object(request.arguments), "Invalid bridge envelope.")
    for key in pairs(request) do
        check(key == "tool" or key == "arguments" or key == "target", "Invalid bridge envelope field.")
    end
    return request
end

local function track_envelope(data, handlers)
    local request = read_envelope(data)
    local handler = handlers[request.tool]
    check(type(handler) == "function", "Unknown bridge tool.")
    return runtime.with_target(request.target, function(project)
        if request.tool == "execute_lua" and runtime.on_main then
            return track_json.encode(runtime.on_main(function()
                return handler(project, request.arguments)
            end))
        end
        return track_json.encode(handler(project, request.arguments))
    end)
end

local function load_tracks()
    ensure_track_runtime()
    if not track_tools then
        local source_directory = bridge_source:match("^@(.*[/\\])") or "." .. separator
        track_tools = {}
        local fx_tools = assert(loadfile(source_directory .. "mcp_reaper_track_fx.lua"))(
            track_json, check, track_common)
        track_common.resolve_fx = fx_tools.resolve_fx
        for _, module in ipairs({"mcp_reaper_tracks.lua", "mcp_reaper_track_envelopes.lua"}) do
            local handlers = assert(loadfile(source_directory .. module))(track_json, check, track_common)
            for name, handler in pairs(handlers) do track_tools[name] = handler end
        end
        for name, handler in pairs(fx_tools) do
            if name ~= "resolve_fx" then track_tools[name] = handler end
        end
    end
    return track_tools
end

local function load_execution()
    ensure_track_runtime()
    if not execution_tools then
        local source_directory = bridge_source:match("^@(.*[/\\])") or "." .. separator
        execution_tools = assert(loadfile(source_directory .. "mcp_reaper_execution.lua"))(
            track_json, check, track_common)
    end
    return execution_tools
end

local handle

local function task_handler(tool)
    if not timeline_tools then
        timeline_tools = assert(loadfile(source_directory .. "mcp_reaper_timeline.lua"))(
            track_json, check, track_common, runtime)
    end
    if not timeline_tools[tool] and not workflow_tools then
        workflow_tools = assert(loadfile(source_directory .. "mcp_reaper_workflows.lua"))(
            track_json, check, track_common, runtime)
    end
    return timeline_tools[tool] or (workflow_tools and workflow_tools[tool])
end

local function edit_step(step, args, project, target)
    local tool, namespace = step.tool, step.namespace
    if args.expected_revision == nil and namespace ~= "midi_json" and namespace ~= "legacy" and tool ~= "call_api" then
        if namespace == "track_json" or namespace == "execution_json" or not runtime.handlers[tool]
            or tool == "execute_lua_typed" or tool == "start_lua_job" then
            -- Typed runtime handlers reject unknown arguments; these handlers accept the project token.
            args.expected_revision = track_common.project_revision(project)
        end
    end
    if namespace == "legacy" then
        local body = step.legacy_request
        check(type(body) == "string" and body:sub(1, #tool + 1) == tool .. "\n", "Invalid legacy edit step.")
        return track_json.decode(handle(body))
    elseif namespace == "midi_json" then
        return track_json.decode(handle_midi(track_json.encode({tool = tool, arguments = args, target = target})))
    elseif namespace == "track_json" then
        local handler = load_tracks()[tool]
        return handler(project, args)
    elseif namespace == "execution_json" then
        local handler = load_execution()[tool]
        return handler(project, args)
    elseif runtime.handlers[tool] then
        return runtime.dispatch(tool, args, target)
    end
    local handler = task_handler(tool)
    check(type(handler) == "function", "Unknown bridge edit tool.")
    return handler(project, args)
end

local action_sections = {main = 0, midi_editor = 32060, midi_event_list = 32061, media_explorer = 32063}

local function context_route(value)
    local id = action_sections[value] or value
    if type(id) ~= "number" or id % 1 ~= 0 then return false end
    return id ~= 0 and id ~= 32060 and id ~= 32061 and id ~= 32063
end

local function require_action_target(request)
    local args = request.arguments
    if (request.tool == "get_action_state" or request.tool == "run_action")
        and type(args) == "table" and context_route(args.section) then
        local pinned = type(request.target) == "table" and type(request.target.instance_id) == "string"
            and type(request.target.project_id) == "string"
        if request.tool == "run_action" then
            check(pinned, "Supply an explicit target.instance_id and target.project_id for a section context route.")
        else
            -- An unpinned inspection may report why it is unavailable, but it cannot mint a token.
            args._context_pinned = pinned
        end
    end
end

local function handle_v013(data)
    ensure_track_runtime()
    local request = read_envelope(data)
    require_action_target(request)
    if request.tool == "legacy_dispatch" then
        local body = request.arguments.request
        check(type(body) == "string" and (body:match("^get_project_name\n")
            or body:match("^inspect_tracks\n") or body:match("^create_midi_item\n")
            or body:match("^create_midi_notes\n")), "Invalid legacy request.")
        return runtime.with_target(request.target, function() return handle(body) end)
    elseif request.tool == "apply_edit_request" then
        return track_json.encode(runtime.apply_edit_request(request.arguments, request.target, edit_step))
    elseif runtime.handlers[request.tool] then
        return track_json.encode(runtime.dispatch(request.tool, request.arguments, request.target))
    end
    local handler = task_handler(request.tool)
    check(type(handler) == "function", "Unknown bridge tool.")
    if (request.tool == "get_action_state" or request.tool == "run_action")
        and request.arguments.section ~= "main" and request.arguments.section ~= 0 then
        return track_json.encode(handler(runtime.project(request.target), request.arguments))
    end
    return runtime.with_target(request.target, function(project)
        return track_json.encode(handler(project, request.arguments))
    end)
end

handle = function(body)
    check(body and #body <= max_request_bytes and body:sub(-1) == "\n", "Invalid bridge request.")
    local command, data = body:match("^([a-z0-9_]+)\n(.*)$")
    if command == "midi_json" then
        return handle_midi(data)
    elseif command == "track_json" then
        return track_envelope(data, load_tracks())
    elseif command == "execution_json" then
        return track_envelope(data, load_execution())
    elseif command == "v013_json" then
        return handle_v013(data)
    end
    check(#body <= max_legacy_request_bytes, "Invalid bridge request.")
    if command == "get_project_name" and data == "" then
        local name = reaper.GetProjectName(0)
        check(type(name) == "string", "REAPER could not read the current project name.")
        return name
    elseif command == "inspect_tracks" and data == "" then
        return inspect_tracks()
    elseif command == "create_midi_item" then
        return create_midi_item(data)
    elseif command == "create_midi_notes" then
        return create_midi_notes(data)
    end
    error("Invalid bridge request.", 0)
end

local max_pending_requests, max_resume_per_turn = 4, 4
local request_scheduler
local shutdown_started, shutdown_deadline

local function write_response(target, ok, result)
    if target.current and not target.current() then return end
    -- A disconnect (claim removal) never proves the mutation failed. The
    -- handler/journal was already allowed to finish, but a late public reply
    -- must not be published after the caller stopped waiting.
    local claim = io.open(target.claimed, "rb")
    if not claim then return end
    claim:close()
    local response = (ok and "ok\n" or "error\n") .. tostring(result)
    local temporary = target.base .. ".reply"
    local output = target.base .. ".res"
    local file = io.open(temporary, "wb")
    local published
    if file then
        local written = file:write(response)
        local closed = file:close()
        published = written and closed and os.rename(temporary, output)
        if not published then
            os.remove(temporary)
        end
    end
    if not os.remove(target.claimed) and published then
        os.remove(output)
    end
end

local function publish_response(entry, ok, result)
    -- A deferred edit may outlive this generation's queue. Once removed,
    -- its pathname is no longer ours, even if a new directory appears.
    if requests_closed then return end
    -- Observe deletion boundaries even after a partially applied/rejected request.
    pcall(runtime.observe_project_changes)
    write_response(entry.key or entry, ok, result)
end

local function scheduler()
    if not request_scheduler then
        request_scheduler = runtime.async.requests({
            handle = handle, complete = publish_response,
            max_pending = max_pending_requests,
            on_error = function(problem)
                reaper.ShowConsoleMsg("MCP REAPER reply publication: " .. tostring(problem) .. "\n")
            end,
        })
    end
    return request_scheduler
end

local function read_claim(base, session, current)
    if not owns_spool() or (current and not current()) then return end
    local claimed = base .. ".run"
    if not os.rename(base .. ".req", claimed) then return end
    local entry = {base = base, claimed = claimed, current = current}
    -- The disk spool survives takeover. Reject an old fallback before reading
    -- the body, resolving the active project or starting an async handler.
    if session and session ~= runtime.session_id then
        write_response(entry, false, "REAPER bridge session changed. Call list_instances again.")
        return
    end
    local request = io.open(claimed, "rb")
    if not request then
        os.remove(claimed)
        return
    end
    local body = request:read(max_request_bytes + 1)
    request:close()
    if current and not current() then return end
    return entry, body
end

local function respond_direct(base, session, current)
    local entry, body = read_claim(base, session, current)
    if not entry then return end
    if track_common and track_common.take_revision_mutation then
        track_common.take_revision_mutation()
    end
    local ok, result = pcall(handle, body)
    local mutated = track_common and track_common.take_revision_mutation
        and track_common.take_revision_mutation()
    if mutated then
        -- An edit reply carries a revision. Give REAPER one deferred turn to
        -- publish its native state-change counter before the caller can read
        -- that revision again. This does not delay read-only RPC probes.
        reaper.defer(function() publish_response(entry, ok, result) end)
    else
        publish_response(entry, ok, result)
    end
end

local function claim_request(base, session, current)
    local entry, body = read_claim(base, session, current)
    if not entry then return false end
    local added, problem = pcall(scheduler().add, scheduler(), entry, body)
    if not added then
        reaper.ShowConsoleMsg("MCP REAPER request claim: " .. tostring(problem) .. "\n")
        os.remove(entry.claimed)
        return false
    end
    return true
end

local function scan_queue(queue, limit, dispatch, timing)
    if queue.current and not queue.current() then return false end
    -- Resume a long listing or a failed claim instead of repeatedly visiting
    -- the same prefix. On reaching the end of an old listing, refresh once
    -- within this turn's budget so a single caller never waits an extra turn.
    local resumed = queue.index > 0
    for _ = 1, limit do
        if queue.index == 0 then reaper.EnumerateFiles(queue.path, -1) end
        local filename = reaper.EnumerateFiles(queue.path, queue.index)
        if not filename then
            queue.index = 0
            if not resumed then return false end
            resumed = false
        else
            queue.index = queue.index + 1
            local session = filename:match("^v3%-([0-9a-f]+)%-%d+%-%d+%-%d+%.req$")
            if (session and #session == 32) or filename:match("^%d+%-%d+%-%d+%.req$")
                or filename:match("^v2%-%d+%-%d+%-%d+%.req$") then
                -- At most one claim attempt, even for the synchronous path.
                local started = timing and reaper.time_precise()
                dispatch(queue.path .. separator .. filename:sub(1, -5), session, queue.current)
                if timing then
                    timing.attempts = timing.attempts + 1
                    timing.dispatch = timing.dispatch + (reaper.time_precise() - started)
                end
                return true
            end
        end
    end
    return false
end

local function poll_request(dispatch, timing)
    if runtime.publication_failed then return end
    if separator == "\\" then
        local now = reaper.time_precise()
        if now < next_windows_poll then return end
        next_windows_poll = now + 0.05
    end
    if not volatile_queue then
        return scan_queue(disk_queue, max_scan_entries, dispatch, timing)
    end

    -- Either queue can receive a short-deadline request just after an empty
    -- scan. Keep both eligible every turn and favor the other queue after a
    -- claim attempt. A lone busy queue can still claim on consecutive turns.
    local first, second = disk_queue, volatile_queue
    if volatile_first then first, second = second, first end
    local budget = max_scan_entries // 2
    if scan_queue(first, budget, dispatch, timing) then
        volatile_first = not volatile_first
    else
        scan_queue(second, budget, dispatch, timing)
    end
end

local function close_request_queue()
    requests_closed = true
    if volatile_queue then
        volatile_queue = nil
        runtime.store.close_request_queue()
    end
end

local function tick(timing)
    local started = timing and reaper.time_precise()
    runtime.tick()
    if timing then timing.tick = timing.tick + (reaper.time_precise() - started) end
end

local sync_bootstrapped = false
local helper_start_deadline

local function flush_startup_trace()
    if not startup_trace_events or startup_trace_flushed then return end
    startup_trace_flushed = true
    local file = io.open(startup_trace_path, "ab")
    if not file then return end
    local function write_entry(source_name, entry)
        local detail = entry.detail ~= nil and json_string(tostring(entry.detail)) or "null"
        file:write('{"source":' .. json_string(source_name)
            .. ',"event":' .. json_string(entry.event)
            .. ',"elapsed_us":' .. tostring(entry.elapsed_us or 0)
            .. ',"detail":' .. detail .. '}\n')
    end
    for _, entry in ipairs(startup_trace_events) do
        write_entry("lua", entry)
    end
    local store = runtime and runtime.store
    if store and store._trace_events then
        for _, entry in ipairs(store._trace_events) do
            write_entry("lua_store", entry)
        end
    end
    if store and store.windows and store.windows._trace_spawns then
        local spawns = store.windows._trace_spawns
        write_entry("lua_spawns", {
            event = "spawn_counts",
            elapsed_us = math.max(0, math.floor((reaper.time_precise() - startup_trace_start) * 1e6 + 0.5)),
            detail = string.format(
                "capture=%d,launch=%d,native_launch=%d,native_publish=%d,native_inventory=%d",
                spawns.capture or 0, spawns.launch or 0, spawns.native_launch or 0,
                spawns.native_publish or 0, spawns.native_inventory or 0
            ),
        })
    end
    file:close()
end

local function poll()
    if requests_closed then return end
    -- Only the disposable isolation probe installs this in-memory accumulator.
    -- Clock the work in this callback, never the wait until the next defer.
    local timing = rawget(_G, "__mcp_reaper_isolation_timing")
    local started = timing and reaper.time_precise()
    if not owns_spool() then
        if request_scheduler then
            request_scheduler:abandon()
            request_scheduler = nil
        end
        -- REAPER is still alive: keep the retirement proof resumable across
        -- deferred turns instead of spinning tick/drain in one callback.
        if not shutdown_started then
            shutdown_started = true
            shutdown_deadline = reaper.time_precise() + 3
            runtime.begin_shutdown("bridge_replaced")
        end
        local status = runtime.step_shutdown()
        if status == "waiting" and reaper.time_precise() < shutdown_deadline then
            reaper.defer(poll)
            return
        end
        runtime.finish_shutdown()
        close_request_queue()
        return
    end
    if runtime.async_available() then
        runtime.step_client()
        -- During startup the helper may already hold the spool handles before
        -- its mailbox is ready. Let it attach before a fallback journal scan
        -- can race it. Bound the grace period if the supervisor never starts.
        helper_start_deadline = helper_start_deadline or reaper.time_precise() + 2
        if runtime.bridge_mode() ~= "starting" or reaper.time_precise() >= helper_start_deadline then
            tick(timing)
            local queue = scheduler()
            queue:drive(max_resume_per_turn)
            if not queue:full() then poll_request(claim_request, timing) end
        end
    else
        if request_scheduler and request_scheduler:pending_count() > 0 then
            request_scheduler:fail_all("The verified bridge-fs fast mode became unavailable; "
                .. "the request outcome is uncertain.")
            request_scheduler:drive(max_resume_per_turn)
        end
        if sync_bootstrapped then poll_request(respond_direct, timing) end
        tick(timing)
        sync_bootstrapped = true
    end
    reaper.defer(poll)
    if startup_trace_events and not startup_trace_flushed then
        trace_event("first_poll_done")
        flush_startup_trace()
    end
    if timing then
        timing.polls = timing.polls + 1
        timing.poll = timing.poll + (reaper.time_precise() - started)
    end
end

ensure_track_runtime()
disk_queue = {path = directory, index = 0}
if runtime.store and runtime.store.open_request_queue and runtime.store.request_queue_current then
    local path = runtime.store.open_request_queue()
    if path then volatile_queue = {path = path, index = 0, current = runtime.store.request_queue_current} end
end
reaper.atexit(function()
    runtime.shutdown("shutdown")
    close_request_queue()
end)
poll()
