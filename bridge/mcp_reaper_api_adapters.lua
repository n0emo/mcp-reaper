local check, common, resources = ...
local adapters = {}
local names = {}
local max_buffer_size = 262144
local accessor_kind, fast_string_kind = "reaper.audio_accessor", "sws.fast_string"

local function exports(functions)
    for _, name in ipairs(functions) do
        if type(reaper[name]) ~= "function" then return false end
    end
    return true
end

local function bind(spec, functions)
    for _, name in ipairs(functions) do names[name] = spec end
    return functions
end

local accessor = {id = "audio_accessor", provider = "reaper", kind = "ownership"}
local samples = {id = "audio_accessor_samples", provider = "reaper", kind = "buffer"}
bind(accessor, {"CreateTakeAudioAccessor", "CreateTrackAudioAccessor", "DestroyAudioAccessor",
    "GetAudioAccessorStartTime", "GetAudioAccessorEndTime", "GetAudioAccessorHash",
    "AudioAccessorStateChanged", "AudioAccessorUpdate", "AudioAccessorValidateState"})
names.GetAudioAccessorSamples = samples

local fast_string = {id = "sws_fast_string", provider = "sws", kind = "ownership"}
local fast_string_buffer = {id = "sws_fast_string_buffer", provider = "sws", kind = "buffer"}
bind(fast_string, {"SNM_CreateFastString", "SNM_DeleteFastString"})
bind(fast_string_buffer, {"SNM_GetFastString", "SNM_GetFastStringLength", "SNM_SetFastString"})
local fast_string_exports = {"SNM_CreateFastString", "SNM_DeleteFastString", "SNM_GetFastString",
    "SNM_GetFastStringLength", "SNM_SetFastString"}

local lifecycle = {id = "native_reascript", provider = "reaper", kind = "callback"}
bind(lifecycle, {"defer", "runloop", "atexit"})
local imgui = {id = "reaimgui_size_callback", provider = "reaimgui", kind = "callback"}
bind(imgui, {"ImGui_CreateFunctionFromEEL", "ImGui_SetNextWindowSizeConstraints"})
local imgui_exports = {"ImGui_CreateContext", "ImGui_ConfigFlags_NoSavedSettings", "ImGui_CreateFunctionFromEEL",
    "ImGui_ValidatePtr", "ImGui_Attach", "ImGui_Detach", "ImGui_SetNextWindowSize",
    "ImGui_SetNextWindowSizeConstraints", "ImGui_Function_GetValue", "ImGui_Begin", "ImGui_End"}

function adapters.callback_available()
    return exports(imgui_exports)
end

adapters.callback_source = [==[
reaper.defer(function()
    local ctx = reaper.ImGui_CreateContext("MCP size callback", reaper.ImGui_ConfigFlags_NoSavedSettings())
    local fn = reaper.ImGui_CreateFunctionFromEEL([[
        calls += 1;
        DesiredSize.x = 260;
    ]])
    reaper.ImGui_Attach(ctx, fn)
    local attached = true
    reaper.atexit(function()
        if attached and reaper.ImGui_ValidatePtr and reaper.ImGui_ValidatePtr(ctx, "ImGui_Context*")
            and reaper.ImGui_ValidatePtr(fn, "ImGui_Function*") then
            reaper.ImGui_Detach(ctx, fn)
        end
    end)
    reaper.ImGui_SetNextWindowSize(ctx, 240, 104)
    reaper.ImGui_SetNextWindowSizeConstraints(ctx, 80, 80, 320, 200, fn)
    if reaper.ImGui_Begin(ctx, "MCP size callback") then reaper.ImGui_End(ctx) end
    local calls = reaper.ImGui_Function_GetValue(fn, "calls")
    reaper.ImGui_Detach(ctx, fn)
    attached = false
    assert(calls >= 1, "ReaImGui did not invoke the size callback.")
end)
]==]

function adapters.describe(namespace, name)
    return namespace == "reaper" and names[name] or nil
end

local function require_args(inputs, count)
    check(inputs.n == count, "The provider adapter requires exactly " .. count .. " wire arguments.")
end

local function fast_text(value)
    check(type(value) == "string" and #value <= max_buffer_size and not value:find("\0", 1, true),
        "SWS fast strings must contain at most 262144 bytes without NUL.")
end

local function create_accessor(project, name, callback, inputs, created)
    require_args(inputs, 1)
    check(type(reaper.DestroyAudioAccessor) == "function", "REAPER did not export the audio accessor destructor.")
    local take = name == "CreateTakeAudioAccessor"
    local owner, native = inputs[1], take and "MediaItem_Take*" or "MediaTrack*"
    check(type(owner) == "userdata" and reaper.ValidatePtr2(project.pointer, owner, native),
        "The audio accessor requires a valid target-project owner handle.")
    local function guid()
        if not take then return reaper.GetTrackGUID(owner) end
        local available, value = reaper.GetSetMediaItemTakeInfo_String(owner, "GUID", "", false)
        return available and value or nil
    end
    local expected = guid()
    check(expected, "REAPER did not supply the audio accessor owner's GUID.")
    local parent = take and reaper.GetMediaItemTake_Item(owner)
    if take then
        check(parent and not reaper.TakeIsMIDI(owner) and reaper.GetMediaItemTake_Source(owner),
            "An audio accessor requires a sampled-audio take.")
    end
    return function()
        local value = callback(owner)
        check(value, "REAPER could not create the audio accessor.")
        return (resources.own(project, value, reaper.DestroyAudioAccessor, function()
            return reaper.ValidatePtr2(project.pointer, owner, native) and guid() == expected
                and (not take or reaper.GetMediaItemTake_Item(owner) == parent)
        end, created, false, accessor_kind))
    end
end

local function dispose(entry)
    return function()
        local problem = resources.dispose(entry)
        check(not problem, problem)
    end
end

local function audio_samples(input)
    require_args(input, 6)
    local rate, channels, position, frames, buffer = table.unpack(input, 2, 6)
    check(common.integer(rate, 1000, 768000) and common.integer(channels, 1, 64)
        and common.finite(position) and common.integer(frames, 1, max_buffer_size)
        and frames * channels <= max_buffer_size, "Invalid audio sample rate, channels, position or frame count.")
    local metatable = type(buffer) == "userdata" and getmetatable(buffer)
    check(type(metatable) == "table" and metatable.__name == "reaper.array" and #buffer >= frames * channels,
        "The reaper.array buffer must hold frames × channels samples.")
end

function adapters.prepare(namespace, name, project, callback, input, created)
    local spec = adapters.describe(namespace, name)
    if spec == accessor or spec == samples then
        if name == "CreateTakeAudioAccessor" or name == "CreateTrackAudioAccessor" then
            return create_accessor(project, name, callback, input, created)
        end
        local entry = resources.provider_owned(project, input[1], accessor_kind)
        if name == "GetAudioAccessorSamples" then
            audio_samples(input)
        elseif name == "GetAudioAccessorHash" then
            require_args(input, 2)
            check(type(input[2]) == "string" and #input[2] <= 128 and not input[2]:find("\0", 1, true),
                "The audio accessor hash requires a string buffer of at most 128 bytes.")
        else
            require_args(input, 1)
            if name == "DestroyAudioAccessor" then return dispose(entry) end
        end
    elseif spec == fast_string or spec == fast_string_buffer then
        check(exports(fast_string_exports), "The installed SWS extension does not export the full fast-string adapter.")
        require_args(input, name == "SNM_SetFastString" and 2 or 1)
        if name == "SNM_CreateFastString" then
            fast_text(input[1])
            return function()
                local value = callback(input[1])
                check(value, "SWS could not allocate a fast string.")
                return (resources.own(project, value, reaper.SNM_DeleteFastString, nil, created, false, fast_string_kind))
            end
        end
        local entry = resources.provider_owned(project, input[1], fast_string_kind)
        if name == "SNM_DeleteFastString" then return dispose(entry) end
        if name == "SNM_SetFastString" then fast_text(input[2]) end
        if name == "SNM_GetFastString" then
            check(reaper.SNM_GetFastStringLength(input[1]) <= max_buffer_size, "The SWS fast string exceeds the bridge buffer limit.")
        end
    end
    return callback
end

return adapters
