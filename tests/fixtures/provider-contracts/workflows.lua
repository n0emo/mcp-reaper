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
local project = state.add_project("workflow-project", "/fixture/workflow.rpp")
state.active_project = project
local runtime = {
    instance_id = "fixture-instance",
    session_id = "fixture-session",
    project_id = function(pointer)
        for _, candidate in ipairs(state.projects) do
            if candidate.pointer == pointer then return candidate.id end
        end
        error("unknown fixture project", 0)
    end,
    start_native_job = function() error("native jobs are outside this fixture", 0) end,
}
local tools = assert(loadfile(H.bridge .. "mcp_reaper_workflows.lua"))(
    json, check, common, runtime)

local function assert_unusable_context(entry)
    H.check(entry.available_context == false, "unavailable action reported an available context")
    H.check(entry.context ~= nil, "unavailable route did not report a context")
    H.check(entry.context.state == "unavailable", "context state was not unavailable")
    H.check(entry.context.context_revision == json.null,
        "unavailable context issued a usable revision")
    H.check(entry.dispatch_route == "unsupported",
        "unavailable context exposed dispatch route " .. tostring(entry.dispatch_route))
end

H.case("section zero uses the main dispatcher and only section zero", function()
    local observed = tools.get_action_state(project.pointer, {section = 0, command = 1000})
    H.check(observed.action.section_id == 0, "main section was resolved incorrectly")
    H.check(observed.action.dispatch_route == "main", "main action was not routed to main")
    H.check(observed.action.available_context == true, "main action was not available")
    local result = tools.run_action(project.pointer, {
        section = 0, command = 1000, expected_revision = observed.revision,
    })
    H.check(result.dispatched == true, "main dispatch was not reported")
    H.check(#state.main_dispatches == 1, "main dispatcher call count was " .. #state.main_dispatches)
    H.check(#state.midi_dispatches == 0, "main action used the MIDI dispatcher")
    H.check(#state.js_dispatches == 0, "main action used the window dispatcher")
end)

H.case("alternate section never reaches the section-zero dispatcher", function()
    local main_before = #state.main_dispatches
    local midi_before = #state.midi_dispatches
    local js_before = #state.js_dispatches
    local observed = tools.get_action_state(project.pointer, {section = 1, command = 1000})
    H.check(observed.action.section_id == 1, "alternate section identity was lost")
    assert_unusable_context(observed.action)
    H.expect_error(function()
        tools.run_action(project.pointer, {
            section = 1, command = 1000, expected_revision = observed.revision,
            expected_context_revision = "ctx-fixture-stale",
        })
    end, "no qualified dispatch route", "alternate section dispatch")
    H.check(#state.main_dispatches == main_before, "alternate section used the main dispatcher")
    H.check(#state.midi_dispatches == midi_before, "alternate section used the MIDI dispatcher")
    H.check(#state.js_dispatches == js_before, "alternate section used the window dispatcher")
end)

H.case("unavailable baseline editor context has no token", function()
    local observed = tools.get_action_state(project.pointer, {section = "midi_editor", command = 1000})
    H.check(observed.action.section_id == 32060, "MIDI editor section identity was lost")
    H.check(observed.action.available_context == false, "MIDI editor was available without an editor")
    H.check(observed.action.context == nil, "unavailable baseline route issued a context token")
    H.check(observed.action.dispatch_route == "midi_editor",
        "baseline route identity should remain visible for diagnostics")
end)

H.case("synthetic qualified route dispatches only with a live context revision", function()
    local route = {signature = "owner-a", ready = true, dispatches = 0}
    H.check(tools.install_context_route(42, {
        route = "qualified_section",
        owner_kind = "other_section",
        probe = function()
            return {
                ready = route.ready,
                reason = route.ready and nil or "context_closed",
                signature = route.signature,
                window = {fixture = true},
            }
        end,
        dispatch = function(project_pointer, command, window, observed)
            route.dispatches = route.dispatches + 1
            H.check(project_pointer == project.pointer, "dispatch project identity changed")
            H.check(command == 2001, "dispatch command identity changed")
            H.check(window ~= nil and observed.signature == route.signature,
                "dispatch did not receive the live observation")
            return true
        end,
    }), "synthetic route installation failed")

    local observed = tools.get_action_state(project.pointer, {section = 42, command = 2001})
    H.check(observed.action.available_context == true, "qualified route was not available")
    H.check(observed.action.dispatch_route == "qualified_section",
        "qualified route used " .. tostring(observed.action.dispatch_route))
    H.check(observed.action.context and observed.action.context.state == "ready",
        "qualified route did not report a ready context")
    local token = observed.action.context and observed.action.context.context_revision
    H.check(type(token) == "string" and #token > 0, "qualified route did not issue a token")

    local result = tools.run_action(project.pointer, {
        section = 42, command = 2001, expected_revision = observed.revision,
        expected_context_revision = token,
    })
    H.check(result.dispatched == true, "qualified dispatch was not reported")
    H.check(route.dispatches == 1, "qualified dispatcher call count was " .. tostring(route.dispatches))
end)

H.case("stale context revision dispatches zero times", function()
    local route = {signature = "owner-a", ready = true, dispatches = 0}
    H.check(tools.install_context_route(43, {
        route = "qualified_section",
        owner_kind = "other_section",
        probe = function()
            return {
                ready = route.ready,
                reason = route.ready and nil or "context_closed",
                signature = route.signature,
                window = {fixture = true},
            }
        end,
        dispatch = function()
            route.dispatches = route.dispatches + 1
            return true
        end,
    }), "synthetic route installation failed")

    local observed = tools.get_action_state(project.pointer, {section = 43, command = 2002})
    local token = observed.action.context and observed.action.context.context_revision
    H.check(type(token) == "string" and #token > 0, "stale guard fixture did not obtain a token")
    route.signature = "owner-b"
    H.expect_error(function()
        tools.run_action(project.pointer, {
            section = 43, command = 2002, expected_revision = observed.revision,
            expected_context_revision = token,
        })
    end, "stale", "stale context dispatch")
    H.check(route.dispatches == 0, "stale context reached the dispatcher")
end)

H.case("context revision is bound to the originating project", function()
    local second = state.add_project("workflow-project-b", "/fixture/workflow-b.rpp")
    local route = {signature = "owner-a", ready = true, dispatches = 0}
    H.check(tools.install_context_route(44, {
        route = "qualified_section",
        owner_kind = "other_section",
        probe = function()
            return {ready = true, signature = route.signature, window = {fixture = true}}
        end,
        dispatch = function()
            route.dispatches = route.dispatches + 1
            return true
        end,
    }), "synthetic route installation failed")

    local observed = tools.get_action_state(project.pointer, {section = 44, command = 2003})
    local token = observed.action.context and observed.action.context.context_revision
    H.check(type(token) == "string" and #token > 0, "project binding fixture did not obtain a token")
    local other = tools.get_action_state(second.pointer, {section = 44, command = 2003})
    H.expect_error(function()
        tools.run_action(second.pointer, {
            section = 44, command = 2003, expected_revision = other.revision,
            expected_context_revision = token,
        })
    end, "different instance, session, project", "cross-project context dispatch")
    H.check(route.dispatches == 0, "cross-project context reached the dispatcher")
end)

H.case("Media Explorer accepts owned dock ancestry and rejects foreign or cyclic owners", function()
    local main, dock, window, content, foreign = {}, {}, {}, {}, {}
    local parents = {[window] = dock, [dock] = main}
    state.active_project = project
    state.main_window = main
    reaper.JS_Window_FindChild = function(parent)
        H.check(parent == main, "Media Explorer lookup escaped the main window")
        return window
    end
    reaper.JS_Window_FindChildByID = function(candidate, id)
        return candidate == window and id == 1001 and content or nil
    end
    reaper.JS_Window_IsWindow = function(candidate) return candidate == window end
    reaper.JS_Window_IsVisible = function(candidate) return candidate == window end
    reaper.JS_Window_GetParent = function(candidate) return parents[candidate] end

    local observed = tools.get_action_state(project.pointer, {section = 32063, command = 1000})
    H.check(observed.action.available_context, "owned docked Media Explorer was rejected")
    local before = #state.js_dispatches
    H.check(tools.run_action(project.pointer, {
        section = 32063, command = 1000, expected_revision = observed.revision,
    }).dispatched, "owned docked action was not dispatched")
    H.check(#state.js_dispatches == before + 1 and state.js_dispatches[#state.js_dispatches].window == window,
        "action did not reach the owned Media Explorer")

    for _, owner in ipairs({foreign, window}) do
        parents[dock] = owner
        observed = tools.get_action_state(project.pointer, {section = 32063, command = 1000})
        H.check(not observed.action.available_context, "foreign or cyclic ownership was accepted")
        H.expect_error(function()
            tools.run_action(project.pointer, {
                section = 32063, command = 1000, expected_revision = observed.revision,
            })
        end, nil, "unsafe Media Explorer dispatch")
        H.check(#state.js_dispatches == before + 1, "unsafe ownership reached the dispatcher")
    end
    parents[window] = main
    H.check(tools.get_action_state(project.pointer, {section = 32063, command = 1000}).action.available_context,
        "direct main-window ownership regressed")
end)

H.finish("provider-workflows")
