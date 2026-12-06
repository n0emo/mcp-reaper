#!/usr/bin/env lua
-- Deterministic offline checks for the runtime adapter, resource and action-context
-- contracts. Run with `lua scripts/test-runtime-offline.lua` from the repository root.

local root = assert(arg[1] or ".", "usage: test-runtime-offline.lua <repository-root>")
if root:sub(-1) == "/" then root = root:sub(1, -2) end
local json = dofile(root .. "/bridge/mcp_reaper_json.lua")

local function check(condition, message)
    if not condition then error(message or "assertion failed", 2) end
end

local guid_counter = 0
local function guid()
    guid_counter = guid_counter + 1
    return string.format("{%08x-0000-0000-0000-%012x}", guid_counter, guid_counter)
end

local project = {id = "p1", pointer = {}}
local other_project = {id = "p2", pointer = {}}
local master = {guid = guid()}
local projects = {project, other_project}

reaper = {
    genGuid = guid,
    GetMasterTrack = function() return master end,
    GetTrackGUID = function(value) return value == master and master.guid or master.guid end,
    GetProjectStateChangeCount = function() return 0 end,
    GetProjectName = function() return "Offline fixture.rpp" end,
    GetAppVersion = function() return "offline" end,
    EnumProjects = function(index)
        if index == -1 or index == 0 then return project end
        if index == 1 then return other_project end
    end,
    GetMainHwnd = function() return {} end,
    LocalizeString = function(value) return value end,
    SectionFromUniqueID = function(id)
        if id == 44444 then return nil end
        return {id = id}
    end,
    kbd_getTextFromCmd = function(command) return "Action " .. tostring(command) end,
    GetToggleCommandStateEx = function() return 0 end,
    MIDIEditor_GetActive = function() return nil end,
    MIDIEditor_GetTake = function() return nil end,
    MIDIEditor_GetMode = function() return 0 end,
    GetSetMediaItemInfo_String = function() return false, "" end,
    GetSetMediaItemTakeInfo_String = function() return false, "" end,
    CountMediaItems = function() return 0 end,
    CountTakes = function() return 0 end,
    TakeIsMIDI = function() return false end,
    GetMediaItemTake_Source = function() return {} end,
    GetMediaItemTake_Item = function() return nil end,
    ValidatePtr2 = function(_, value) return value ~= nil end,
    GetAudioAccessorSamples = function() return 1 end,
    GetAudioAccessorHash = function() return "" end,
    CreateTrackAudioAccessor = function() return {} end,
    CreateTakeAudioAccessor = function() return {} end,
    DestroyAudioAccessor = function() end,
    GetAudioAccessorStartTime = function() return 0 end,
    GetAudioAccessorEndTime = function() return 1 end,
    AudioAccessorStateChanged = function() return false end,
    AudioAccessorUpdate = function() end,
    AudioAccessorValidateState = function() return true end,
}

local common = {
    finite = function(value) return type(value) == "number" and value == value and math.abs(value) < math.huge end,
    integer = function(value, minimum, maximum)
        return type(value) == "number" and value % 1 == 0 and value >= minimum and value <= maximum
    end,
    guid = function(value) return type(value) == "string" and value:upper() or nil end,
    utf8_string = function(value) return value end,
}

local context = {new_id = function()
    guid_counter = guid_counter + 1
    return string.format("%032x", guid_counter)
end, session_id = "session-a", projects = function() return projects end, project_by_id = function(id)
    for _, item in ipairs(projects) do if item.id == id then return item end end
end, diagnostic = function(problem) return tostring(problem) end,
    report_cleanup = function() end}

local resources = assert(loadfile(root .. "/bridge/mcp_reaper_runtime_resources.lua"))(
    json, check, common, context)
local adapters = assert(loadfile(root .. "/bridge/mcp_reaper_api_adapters.lua"))(check, common, resources)

-- Provider descriptors -------------------------------------------------------
local cases = json.decode(io.open(root .. "/tests/fixtures/planned/runtime/cases.json", "rb"):read("*a"))
local descriptors, probes = {}, {}
for _, case in ipairs(cases) do
    local schema = case.schema
    if schema == "schemas/planned/runtime/provider-adapter.schema.json" then
        descriptors[#descriptors + 1] = case
    elseif schema == "schemas/planned/runtime/capability-probe.schema.json" then
        probes[#probes + 1] = case
    end
end

local function environment(value, overrides)
    local exports = {}
    for _, name in ipairs(value.required_exports or {}) do exports[name] = function() end end
    local result = {exports = exports, provider_id = value.provider_id,
        provider_version = value.provider_version, profile_id = value.profile_id,
        inventory_revision = value.inventory_revision, adapter_id = overrides and overrides.adapter_id or nil}
    for key, item in pairs(overrides or {}) do result[key] = item end
    return result
end

assert(#descriptors >= 5 and #probes >= 4, "The planned runtime fixtures are incomplete.")
assert(adapters.validate_descriptor(descriptors[1].value, environment(descriptors[1].value)))
assert(not pcall(adapters.validate_descriptor, descriptors[2].value, environment(descriptors[2].value)),
    "An owned descriptor without a destructor must be rejected.")
assert(adapters.validate_descriptor(descriptors[3].value, environment(descriptors[3].value)))
assert(not pcall(adapters.validate_descriptor, descriptors[4].value, environment(descriptors[4].value)),
    "A callback descriptor must use native_script lifetime.")
assert(not pcall(adapters.validate_descriptor, descriptors[5].value, environment(descriptors[5].value)),
    "A borrowed resource cannot declare a destructor.")

local original_environment = environment(descriptors[1].value)
local duplicate = json.decode(json.encode(descriptors[1].value))
duplicate.buffers[2] = json.decode(json.encode(duplicate.buffers[1]))
assert(not pcall(adapters.validate_descriptor, duplicate, original_environment),
    "Duplicate buffer slots must be rejected.")
local mismatch = json.decode(json.encode(descriptors[1].value))
mismatch.provider_version = "other"
assert(not pcall(adapters.validate_descriptor, mismatch, original_environment),
    "A descriptor for another provider version must be rejected.")
local missing = json.decode(json.encode(descriptors[1].value))
missing.required_exports[#missing.required_exports + 1] = "MissingExport"
assert(not pcall(adapters.validate_descriptor, missing, original_environment),
    "A descriptor with an unresolved export must be rejected.")
local bad_slots = environment(descriptors[1].value,
    {signatures = {GetAudioAccessorSamples = {parameters = 5, results = 1}}})
assert(not pcall(adapters.validate_descriptor, descriptors[1].value, bad_slots),
    "A buffer slot outside the compiled signature must be rejected.")

-- Buffer preflight and overflow-safe products ------------------------------
local spec = descriptors[1].value.buffers[1]
local function buffer(length)
    local values = {}
    for index = 1, length do values[index] = 0 end
    return setmetatable(values, {__name = "reaper.array"})
end
local function inputs(frames, channels, value)
    return {[1] = {}, [3] = channels, [5] = frames, [6] = value}
end
local required, available = adapters.preflight_buffer(spec, inputs(5, 3, buffer(15)))
assert(required == 15 and available == 15)
assert(not pcall(adapters.preflight_buffer, spec, inputs(5, 3, buffer(14))),
    "An undersized buffer must fail before the native call.")
assert(not pcall(adapters.preflight_buffer, spec, inputs(262144, 2, buffer(15))),
    "An overflowing frame × channel product must fail before the native call.")
assert(not pcall(adapters.bounded_product, {262144, 2}, 262144))
local wrong_storage = inputs(5, 3, {0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0})
assert(not pcall(adapters.preflight_buffer, spec, wrong_storage),
    "A non-reaper.array storage value must be rejected.")

-- Ownership, borrowing and stale handles -----------------------------------
local destroyed = 0
local value = {}
local _, owned = resources.own(project, value, function() destroyed = destroyed + 1 end, nil, nil, false,
    "fixture.owned")
assert(resources.provider_owned(project, value, "fixture.owned") == owned)
local handle = resources.export(project, value)
assert(handle.id and handle.session_id == context.session_id and handle.project_id == project.id)
assert(resources.dispose(owned) == nil and destroyed == 1)
assert(resources.dispose(owned) == nil and destroyed == 1, "A disposed resource must never be retried.")
assert(not pcall(resources.provider_owned, project, value, "fixture.owned"))

local borrowed_value, borrowed_ok = {}, true
resources.borrow(project, borrowed_value, function() return borrowed_ok end)
local borrowed_handle = resources.export(project, borrowed_value)
borrowed_ok = false
assert(not pcall(resources.resolve, project, borrowed_handle),
    "A borrowed resource must expire with its owner without invoking a destructor.")
assert(not pcall(resources.resolve, other_project, borrowed_handle),
    "A handle from another project must be rejected.")

local stale = {session_id = "other", project_id = project.id, id = "dead", kind = "table"}
assert(not pcall(resources.resolve, project, stale), "A stale session handle must be rejected.")

local cleanup_value = {}
local _, cleanup_entry = resources.own(project, cleanup_value, function() error("native destructor failed") end,
    nil, nil, false, "fixture.error")
local cleanup_error = resources.dispose(cleanup_entry)
assert(type(cleanup_error) == "string" and cleanup_error:find("native destructor failed"))
assert(resources.stats().destroy_errors >= 1)
assert(resources.dispose(cleanup_entry) == nil)

-- Action contexts and bounded cache ----------------------------------------
local guid_pattern = "^{" .. ("%x"):rep(8) .. ("%-" .. ("%x"):rep(4)):rep(3)
    .. "%-" .. ("%x"):rep(12) .. "}$"
local track_common = assert(loadfile(root .. "/bridge/mcp_reaper_track_common.lua"))(
    json, check, guid_pattern)
local pointer_projects = {[project.pointer] = project, [other_project.pointer] = other_project}
local runtime = {instance_id = "instance-a", session_id = "session-a", project_id = function(value)
    local found = pointer_projects[value]
    return found and found.id or value.id
end, project = function() return project.pointer end}
local workflows = assert(loadfile(root .. "/bridge/mcp_reaper_workflows.lua"))(
    json, check, track_common, runtime)

local function state(section, command, extra)
    local args = {section = section, command = command}
    for key, item in pairs(extra or {}) do args[key] = item end
    return workflows.get_action_state(project.pointer, args).action
end

local main = state("main", 40022)
assert(main.dispatch_route == "main" and main.available_context and main.interaction == "opens_dialog")
local prompt = state(0, 2000)
assert(prompt.interaction == "prompts_for_input" and not prompt.available_context)
local inline = state(32062, 1)
assert(inline.dispatch_route == "unsupported" and not inline.available_context)
assert(inline.context.state == "unavailable" and inline.context.reason == "unqualified_route")
assert(inline.context.context_revision == json.null)
local crossfade = state(32065, 1)
assert(crossfade.dispatch_route == "unsupported" and crossfade.context.owner_kind == "crossfade")
local alternate = state(1, 1)
assert(alternate.dispatch_route == "unsupported" and alternate.context.owner_kind == "alternate_main")
local unknown = state(12345, 1)
assert(unknown.dispatch_route == "unsupported" and unknown.context.reason == "unsupported_context")
assert(not pcall(state, 44444, 1), "A section absent from the native catalog must fail.")
assert(not pcall(workflows.run_action, project.pointer, {section = 32062, command = 1,
    expected_revision = track_common.project_revision(project.pointer)}),
    "An unqualified section must not dispatch.")

local dispatched = 0
local ready = {route = "inline_midi", owner_kind = "inline_midi", requires_target = true,
    probe = function(_, section_id, command)
        return {ready = true, owner = {window = "w1", take = "t1"}, signature = "owner-one", window = {}}
    end,
    dispatch = function() dispatched = dispatched + 1; return true end}
workflows.install_context_route(32062, ready)
local revision = track_common.project_revision(project.pointer)
local ready_state = state(32062, 2)
assert(ready_state.dispatch_route == "inline_midi" and ready_state.available_context)
assert(ready_state.context.state == "ready" and #ready_state.context.context_revision > 0)
local token = ready_state.context.context_revision
assert(not pcall(workflows.run_action, project.pointer, {section = 32062, command = 2,
    expected_revision = revision, expected_context_revision = "ctx-stale"}),
    "A stale or unknown context token must be rejected.")
assert(dispatched == 0)
local result = workflows.run_action(project.pointer, {section = 32062, command = 2,
    expected_revision = revision, expected_context_revision = token})
assert(result.dispatched and dispatched == 1)

ready.probe = function(_, section_id, command)
    return {ready = true, owner = {window = "w2", take = "t2"}, signature = "owner-two", window = {}}
end
local changed = state(32062, 2)
assert(changed.context.context_revision ~= token, "Changed observations must mint a new token.")
assert(not pcall(workflows.run_action, project.pointer, {section = 32062, command = 2,
    expected_revision = revision, expected_context_revision = token}),
    "A token invalidated by a changed owner must be rejected.")
assert(dispatched == 1)

-- A bounded 256-entry LRU cache evicts the oldest token.
local newest = changed.context.context_revision
for command = 100, 355 do state(32062, command) end
assert(not pcall(workflows.run_action, project.pointer, {section = 32062, command = 2,
    expected_revision = revision, expected_context_revision = newest}),
    "The context cache must evict the least recently used token.")
assert(dispatched == 1)

-- Callback lifecycle observation is structural only: the fake provider proves the
-- bridge records register/invoke/detach/quiescence transitions and retains values.
local exits, events = {}, {}
reaper.atexit = function(callback) exits[#exits + 1] = callback end
reaper.ImGui_ConfigFlags_NoSavedSettings = function() return 0 end
reaper.ImGui_CreateContext = function() return {kind = "context"} end
reaper.ImGui_CreateFunctionFromEEL = function() return {kind = "function", calls = 0, attached = false} end
reaper.ImGui_ValidatePtr = function(value) return value ~= nil end
reaper.ImGui_Attach = function(_, callback) callback.attached = true end
reaper.ImGui_Detach = function(_, callback) callback.attached = false end
reaper.ImGui_SetNextWindowSize = function() end
reaper.ImGui_SetNextWindowSizeConstraints = function(_, _, _, _, _, callback)
    if callback.attached then callback.calls = callback.calls + 1 end
end
reaper.ImGui_Begin = function() return true end
reaper.ImGui_End = function() end
reaper.ImGui_Function_GetValue = function(callback, key) return callback[key] end
mcp = {observe_callback = function(event) events[#events + 1] = event end}
assert(load(adapters.callback_source, "callback-source", "t", _G))()
assert(events[1] == "constructed" and events[2] == "registered")
assert(events[3] == "invoked" and events[4] == "invoked_again")
assert(events[5] == "detached_once" and events[6] == "quiescent_after_detach")
assert(events[7] == "completed")
for _, callback in ipairs(exits) do callback() end
assert(events[#events] == "exit_guard")
mcp = nil

local missing_provider = adapters.inspect_provider("go", {"Go_Open", "Go_Close"}, {})
assert(missing_provider.status == "blocked" and #missing_provider.missing_exports == 2)
assert(adapters.inspect_provider("reaper", {"GetTrackGUID"}, reaper).status == "available")

-- The shared RT-05 fixture must complete the same canonical payload in the
-- standalone wrapper path without a mcp table.
local deferred, fixture_exits = {}, {}
local output = os.tmpname()
os.remove(output)
local ext = {["mcp-composition:output"] = output, ["mcp-composition:mode"] = "standalone"}
reaper.GetExtState = function(section, key) return ext[section .. ":" .. key] or "" end
reaper.SetExtState = function(section, key, value) ext[section .. ":" .. key] = value end
reaper.get_action_context = function() return true, "standalone-composition.lua", 0, 1000 end
reaper.defer = function(callback) deferred[#deferred + 1] = callback end
reaper.atexit = function(callback) fixture_exits[#fixture_exits + 1] = callback end
gfx = {init = function() end, set = function() end, rect = function() end,
    update = function() end, quit = function() end}
assert(loadfile(root .. "/tests/fixtures/runtime-composition.lua"))()
assert(#deferred == 1)
for _ = 1, 4 do
    local callback = table.remove(deferred, 1)
    if callback then callback() end
end
assert(#deferred == 0, "The standalone composition fixture did not finish its defer chain.")
local file = assert(io.open(output, "rb"))
local payload = json.decode(file:read("*a"))
file:close()
assert(payload.data.tuple[2].type == "nil" and payload.data.tuple[3].value == "3")
assert(payload.data.binary.value == "00ff")
assert(payload.data.above_2_53.value == "9007199254740993")
assert(payload.data.alias.entries[1].value.id == "graph")
assert(payload.ui.gfx_initialized and payload.ui.gfx_closed)
assert(payload.action_context.command_positive and payload.action_context.lua_source)
for _, callback in ipairs(fixture_exits) do callback() end
local cleanup = io.open(output .. ".cleanup", "rb")
assert(cleanup and cleanup:read("*l") == "observed")
cleanup:close()
local observations = assert(io.open(output .. ".observation.json", "rb"))
local observation = json.decode(observations:read("*a"))
observations:close()
assert(observation.mode == "standalone" and observation.cleanup == "observed")
for _, suffix in ipairs({"", ".observation.json", ".cleanup"}) do os.remove(output .. suffix) end

local status = adapters.status()
assert(not status.audio_accessor and not status.audio_accessor_samples,
    "The stock audio adapter should validate against the available exports.")
assert(status.sws_fast_string and status.reaimgui_size_callback,
    "Absent optional providers must be reported as blocked, never qualified.")
assert(#adapters.coverage() >= 4)
print("Offline runtime adapter, resource, callback, action-context and composition checks passed.")
