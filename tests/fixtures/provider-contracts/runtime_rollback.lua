local harness_path = os.getenv("MCP_REAPER_ROOT") .. "/tests/fixtures/provider-contracts/harness.lua"
local H = assert(loadfile(harness_path))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()

local spool = os.getenv("MCP_REAPER_TEST_SPOOL")
H.check(type(spool) == "string" and #spool > 0 and spool:sub(1, 1) == "/",
    "MCP_REAPER_TEST_SPOOL must be an absolute directory")

local reaper, state = fake.new()
_G.reaper = reaper
local project = state.add_project("runtime-project", "/fixture/runtime.rpp")
state.active_project = project
local track = state.add_track(project, H.guid(500))
local track_guid = state.object(track).guid

local json = H.json
local common = H.common()
local runtime = assert(loadfile(H.bridge .. "mcp_reaper_runtime.lua"))(
    json, H.check, common, spool, H.bridge)

H.case("call_api rolls back an owned constructor when result encoding fails", function()
    local resolved = runtime.handlers.resolve_resource({
        kind = "track",
        guid = track_guid,
    }, nil)
    H.check(resolved and resolved.resource, "could not obtain a track handle")
    local accessor = state.add_accessor()
    local before = state.destroyed_accessors or 0
    local callback = function(owner)
        H.check(owner == track, "constructor callback received the wrong owner")
        -- Invalidate the owner identity after construction, before the bridge
        -- exports/encodes the returned resource.
        state.set_guid(track, H.guid(901))
        return accessor
    end
    local arguments = json.array()
    arguments[1] = {type = "handle", value = resolved.resource.handle}

    local result = runtime.call_api(callback, arguments, nil, function(inputs)
        H.check(inputs.n == 1 and inputs[1] == track, "wire arguments were not resolved")
    end, "reaper", "CreateTrackAudioAccessor")

    H.check(result.status == "result_error",
        "encoding failure status was " .. tostring(result.status))
    H.check(type(result.error) == "string" and result.error:find("expired", 1, true) ~= nil,
        "encoding failure did not explain the invalid resource: " .. tostring(result.error))
    H.check((state.destroyed_accessors or 0) == before + 1,
        "constructor rollback destructor count was " .. tostring((state.destroyed_accessors or 0) - before))
end)

H.finish("provider-runtime-rollback")
