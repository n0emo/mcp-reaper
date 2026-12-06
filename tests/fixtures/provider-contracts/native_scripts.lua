local harness_path = os.getenv("MCP_REAPER_ROOT") .. "/tests/fixtures/provider-contracts/harness.lua"
local H = assert(loadfile(harness_path))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()

local json = H.json
local wire = assert(loadfile(H.bridge .. "mcp_reaper_runtime_wire.lua"))(json, H.check)
local section = "mcp-reaper-native-scripts"
local instance = "11111111111111111111111111111111"
local session = "22222222222222222222222222222222"
local project_id = "33333333333333333333333333333333"
local command_id = 42001
local script_id = instance .. "-44444444444444444444444444444444"

local function run_native(options)
    options = options or {}
    local reaper, state = fake.new()
    _G.reaper = reaper
    local project = state.add_project(project_id, "/fixture/native-script.rpp")
    state.active_project = project
    state.action_context = {options.section or 0, command_id}

    local record = {
        script_id = script_id,
        instance_id = instance,
        session_id = session,
        project_id = project_id,
        state = options.record_state or "starting",
        source_name = "fixture native script",
        command_id = command_id,
        created_unix_ms = 1,
        section_id = 0,
    }
    local store = {
        directory = "/fixture/store",
        instances_directory = "/fixture/store/instances",
        root = "/fixture/store",
        read_record = function() return record end,
        publish_record = function(_, value)
            record = value
            return true
        end,
    }
    state.set_ext(section, "session:/fixture/store", session)

    local context = {
        native = true,
        store = store,
        script_id = script_id,
        source = options.source or "FIXTURE_MARKER = 1",
        arguments = json.encode(json.array()),
    }
    assert(loadfile(H.bridge .. "mcp_reaper_native_scripts.lua"))(
        json, H.check, nil, context, wire)
    return reaper, state, record
end

H.case("native wrapper refuses an alternate action section", function()
    _G.FIXTURE_ALT_MARKER = nil
    local reaper, state, record = run_native({
        section = 1,
        source = "FIXTURE_ALT_MARKER = (FIXTURE_ALT_MARKER or 0) + 1",
    })
    H.check(_G.FIXTURE_ALT_MARKER == nil, "alternate section executed the native script body")
    H.check(record.state == "starting", "alternate section changed the launch state")
    H.check(state.get_ext(section, script_id) == "", "alternate section issued a running token")
    H.check(#state.deferred == 0, "alternate section registered a native callback")
end)

H.case("native wrapper refuses a stale starting record", function()
    _G.FIXTURE_STALE_RECORD_MARKER = nil
    local _, state, record = run_native({
        record_state = "running",
        source = "FIXTURE_STALE_RECORD_MARKER = 1",
    })
    H.check(_G.FIXTURE_STALE_RECORD_MARKER == nil, "stale launch record executed the script body")
    H.check(record.state == "running", "stale launch record was mutated")
    H.check(state.get_ext(section, script_id) == "", "stale launch record issued a running token")
end)

H.case("native section-zero launch registers a guarded callback", function()
    _G.FIXTURE_POSITIVE_MARKER = nil
    local _, state, record = run_native({
        source = [[
FIXTURE_POSITIVE_MARKER = 0
reaper.defer(function()
    FIXTURE_POSITIVE_MARKER = FIXTURE_POSITIVE_MARKER + 1
end)
]],
    })
    H.check(_G.FIXTURE_POSITIVE_MARKER == 0, "native script body did not run")
    H.check(record.state == "running", "section-zero launch did not reach running")
    H.check(state.get_ext(section, script_id) == "running", "section-zero launch did not set its token")
    H.check(#state.deferred == 1, "native defer callback was not registered")
    state.deferred[1]()
    H.check(_G.FIXTURE_POSITIVE_MARKER == 1,
        "live native callback count was " .. tostring(_G.FIXTURE_POSITIVE_MARKER))
end)

H.case("stale native running token dispatches zero callbacks", function()
    _G.FIXTURE_GUARD_MARKER = nil
    local reaper, state = run_native({
        source = [[
FIXTURE_GUARD_MARKER = 0
reaper.defer(function()
    FIXTURE_GUARD_MARKER = FIXTURE_GUARD_MARKER + 1
end)
]],
    })
    H.check(#state.deferred == 1, "native defer callback was not registered")
    reaper.SetExtState(section, script_id, "fixture stale token", false)
    state.deferred[1]()
    H.check(_G.FIXTURE_GUARD_MARKER == 0, "stale native token dispatched the callback body")
end)

H.case("ended bridge session stops native callbacks without dispatch", function()
    _G.FIXTURE_SESSION_MARKER = nil
    local reaper, state = run_native({
        source = [[
FIXTURE_SESSION_MARKER = 0
reaper.defer(function()
    FIXTURE_SESSION_MARKER = FIXTURE_SESSION_MARKER + 1
end)
]],
    })
    H.check(#state.deferred == 1, "native defer callback was not registered")
    reaper.SetExtState(section, "session:/fixture/store", "another-session", false)
    state.deferred[1]()
    H.check(_G.FIXTURE_SESSION_MARKER == 0, "ended bridge session dispatched the callback body")
end)

H.finish("provider-native-scripts")
