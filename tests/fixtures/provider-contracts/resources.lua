local harness_path = os.getenv("MCP_REAPER_ROOT") .. "/tests/fixtures/provider-contracts/harness.lua"
local H = assert(loadfile(harness_path))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()

local reaper, state = fake.new()
_G.reaper = reaper

local check = function(condition, message)
    if not condition then error(message, 0) end
end
local json = H.json
local common = H.common()
local projects, projects_by_id = {}, {}
for index, id in ipairs({"project-a", "project-b"}) do
    local project = state.add_project(id, "/fixture/" .. id .. ".rpp")
    projects[index], projects_by_id[id] = project, project
end
local project_a, project_b = projects[1], projects[2]
local next_id = 0
local cleanup_errors = {}
local context = {
    session_id = "fixture-session",
    new_id = function()
        next_id = next_id + 1
        return "resource-" .. tostring(next_id)
    end,
    projects = function() return projects end,
    project_by_id = function(id) return projects_by_id[id] end,
    diagnostic = function(problem) return tostring(problem) end,
    report_cleanup = function(problem) cleanup_errors[#cleanup_errors + 1] = problem end,
}
local resources = assert(loadfile(H.bridge .. "mcp_reaper_runtime_resources.lua"))(
    json, check, common, context)
local adapters = assert(loadfile(H.bridge .. "mcp_reaper_api_adapters.lua"))(
    check, common, resources)

local function buffer(length)
    local value = H.userdata()
    debug.setmetatable(value, {
        __name = "reaper.array",
        __len = function() return length end,
    })
    return value
end

local function adapter_accessor(project, track)
    local accessor = state.add_accessor()
    local created = {}
    local callback = function(owner)
        H.check(owner == track, "constructor received the wrong owner")
        return accessor
    end
    local prepare = adapters.prepare("reaper", "CreateTrackAudioAccessor", project, callback,
        {n = 1, [1] = track}, created)
    return prepare(), created, accessor
end

H.case("owned accessor invokes its destructor exactly once", function()
    local track = state.add_track(project_a)
    local accessor, created = adapter_accessor(project_a, track)
    H.check(#created == 1, "the constructor did not register its cleanup obligation")
    local handle = resources.export(project_a, accessor)
    local released = resources.release(project_a, handle)
    H.check(released.released == true, "release did not report success")
    H.check(released.cleanup_error == nil, "release reported an unexpected cleanup error")
    H.check(state.object(accessor).destroyed == 1,
        "owned destructor count was " .. tostring(state.object(accessor).destroyed))
    H.expect_error(function() resources.release(project_a, handle) end,
        "unknown or has expired", "second release")
    H.check(state.object(accessor).destroyed == 1, "destructor was retried after release")
end)

H.case("destructor failure is reported once and never retried", function()
    local accessor = state.add_accessor()
    state.object(accessor).throw_on_destroy = true
    local value = resources.own(project_a, accessor, function(owner)
        reaper.DestroyAudioAccessor(owner)
        error("fixture destructor failure", 0)
    end, nil, {}, false, "fixture.owned")
    local handle = resources.export(project_a, value)
    local released = resources.release(project_a, handle)
    H.check(released.released == true, "release did not report success")
    H.check(type(released.cleanup_error) == "string"
        and released.cleanup_error:find("fixture destructor failure", 1, true) ~= nil,
        "destructor error was not preserved")
    H.check(state.object(accessor).destroyed == 1, "throwing destructor call count is not one")
    H.expect_error(function() resources.release(project_a, handle) end,
        "unknown or has expired", "release after throwing destructor")
    H.check(state.object(accessor).destroyed == 1, "throwing destructor was retried")
end)

H.case("borrowed resource has no destructor and expires with its owner", function()
    local track = state.add_track(project_a)
    local expected = state.object(track).guid
    resources.borrow(project_a, track, function(value, project)
        return reaper.ValidatePtr2(project, value, "MediaTrack*")
            and state.object(value).guid == expected
    end)
    local handle = resources.export(project_a, track)
    local destroyed_before = state.destroyed_accessors or 0
    H.check(resources.resolve(project_a, handle) == track, "borrowed resource did not resolve")
    state.set_guid(track, H.guid(700))
    H.expect_error(function() resources.resolve(project_a, handle) end,
        "expired", "borrowed resource after GUID invalidation")
    H.check((state.destroyed_accessors or 0) == destroyed_before,
        "borrowed resource invoked a destructor")
end)

H.case("wrong project, kind and reused owner are rejected", function()
    local track = state.add_track(project_a)
    local accessor, created = adapter_accessor(project_a, track)
    H.check(#created == 1, "accessor was not registered")
    local handle = resources.export(project_a, accessor)

    H.expect_error(function()
        resources.provider_owned(project_b, accessor, "reaper.audio_accessor")
    end, "target project", "wrong project provider handle")

    local wrong_kind = {
        session_id = handle.session_id,
        project_id = handle.project_id,
        id = handle.id,
        kind = "wrong.kind",
    }
    H.expect_error(function() resources.resolve(project_a, wrong_kind) end,
        "unknown or has expired", "wrong resource kind")
    H.check(resources.resolve(project_a, handle) == accessor, "valid handle stopped resolving")

    state.set_project(track, project_b)
    H.expect_error(function()
        resources.provider_owned(project_a, accessor, "reaper.audio_accessor")
    end, "expired", "reused owner pointer")
    H.check(state.object(accessor).destroyed == 1,
        "owner pointer reuse did not dispose the owned resource exactly once")
end)

H.case("owner GUID invalidation disposes an owned resource once", function()
    local track = state.add_track(project_a)
    local accessor, created = adapter_accessor(project_a, track)
    H.check(#created == 1, "accessor was not registered")
    state.set_guid(track, H.guid(701))
    H.expect_error(function()
        resources.provider_owned(project_a, accessor, "reaper.audio_accessor")
    end, "expired", "GUID invalidation")
    H.check(state.object(accessor).destroyed == 1,
        "GUID invalidation did not dispose the owned resource exactly once")
    H.expect_error(function()
        resources.provider_owned(project_a, accessor, "reaper.audio_accessor")
    end, nil, "repeated GUID invalidation")
    H.check(state.object(accessor).destroyed == 1,
        "GUID invalidation retried the destructor")
end)

H.case("audio buffers reject bad products before the native call", function()
    local accessor = state.add_accessor()
    local destroyed = 0
    resources.own(project_a, accessor, function(owner)
        destroyed = destroyed + 1
        reaper.DestroyAudioAccessor(owner)
    end, nil, {}, false, "reaper.audio_accessor")

    local native_calls = 0
    local native = function()
        native_calls = native_calls + 1
        return 1
    end

    local cases = {
        {"product overflow", {48000, 64, 0, 65536, buffer(4194304)}},
        {"product just over limit", {48000, 2, 0, 131073, buffer(262146)}},
        {"negative frames", {48000, 1, 0, -1, buffer(1)}},
        {"nonintegral frames", {48000, 1, 0, 1.5, buffer(2)}},
        {"negative channels", {48000, -1, 0, 1, buffer(1)}},
        {"nonintegral channels", {48000, 1.5, 0, 1, buffer(2)}},
        {"zero frames", {48000, 1, 0, 0, buffer(1)}},
        {"wrong buffer type", {48000, 1, 0, 1, {}}},
        {"undersized buffer", {48000, 2, 0, 2, buffer(3)}},
    }
    for _, case in ipairs(cases) do
        local input = {n = 6, [1] = accessor, [2] = case[2][1], [3] = case[2][2],
            [4] = case[2][3], [5] = case[2][4], [6] = case[2][5]}
        H.expect_error(function()
            adapters.prepare("reaper", "GetAudioAccessorSamples", project_a, native, input, {})
        end, nil, case[1])
        H.check(native_calls == 0, case[1] .. " reached the native data call")
    end

    local valid = {n = 6, [1] = accessor, [2] = 48000, [3] = 2, [4] = 0,
        [5] = 128, [6] = buffer(256)}
    local invoke = adapters.prepare("reaper", "GetAudioAccessorSamples", project_a, native, valid, {})
    H.check(type(invoke) == "function", "a valid buffer did not return an invocable adapter")
    local status = invoke()
    H.check(status == 1, "valid buffer did not return the native status")
    H.check(native_calls == 1, "valid buffer native call count was " .. tostring(native_calls))
    H.check(destroyed == 0, "valid buffer unexpectedly destroyed its accessor")
end)

H.case("constructor rollback releases an allocated value once when registration fails", function()
    local validator = function() return true end
    local added = 0
    while true do
        local ok = pcall(resources.borrow, project_a, {}, validator)
        if not ok then break end
        added = added + 1
        H.check(added <= 512, "resource registry accepted more than 512 entries")
    end
    H.check(added > 0, "could not fill the resource registry")

    local value = H.userdata()
    local destroyed = 0
    H.expect_error(function()
        resources.own(project_a, value, function()
            destroyed = destroyed + 1
        end, nil, {}, false, "fixture.owned")
    end, "registry is full", "constructor registration rollback")
    H.check(destroyed == 1, "constructor rollback destructor count was " .. tostring(destroyed))
end)

H.finish("provider-resources")
