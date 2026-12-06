-- Instrumented fake REAPER host shared by the offline conformance fixtures.
-- Only the surface exercised by the production bridge modules is implemented.

local fake = {}

local function userdata()
    return assert(io.tmpfile())
end

local function next_guid(state)
    state.guid_sequence = state.guid_sequence + 1
    local number = state.guid_sequence
    return string.format("{%08X-0000-0000-0000-%012X}", number, number)
end

function fake.new()
    local reaper = {}
    local state = {
        projects = {}, tracks = {}, items = {}, takes = {}, sources = {},
        objects = setmetatable({}, {__mode = "k"}),
        ext = {}, deferred = {}, exits = {}, logs = {},
        guid_sequence = 0, main_dispatches = {}, midi_dispatches = {}, js_dispatches = {},
        action_context = {0, 0}, action_names = {}, toggle_states = {},
        unavailable_sections = {}, project_change_count = 0, active_project = nil,
        time = 0,
    }

    local function register(value, metadata)
        state.objects[value] = metadata
        return value
    end

    function state.add_project(id, path)
        local pointer = register(userdata(), {kind = "project", native = "ReaProject*", id = id})
        local master = register(userdata(), {
            kind = "track", native = "MediaTrack*", project = pointer,
            guid = next_guid(state), master = true,
        })
        local project = {
            id = id, pointer = pointer, master = master, path = path or id,
            index = #state.projects, active = false,
        }
        state.tracks[pointer] = {}
        state.projects[#state.projects + 1] = project
        if not state.active_project then state.active_project = project end
        return project
    end

    function state.add_track(project, guid)
        local track = register(userdata(), {
            kind = "track", native = "MediaTrack*", project = project.pointer,
            guid = guid or next_guid(state),
        })
        state.tracks[project.pointer][#state.tracks[project.pointer] + 1] = track
        return track
    end

    function state.add_item(project, guid)
        local item = register(userdata(), {
            kind = "item", native = "MediaItem*", project = project.pointer,
            guid = guid or next_guid(state),
        })
        state.items[project.pointer] = state.items[project.pointer] or {}
        state.items[project.pointer][#state.items[project.pointer] + 1] = item
        return item
    end

    function state.add_take(item, guid, source)
        local take = register(userdata(), {
            kind = "take", native = "MediaItem_Take*", project = state.objects[item].project,
            guid = guid or next_guid(state), parent_item = item, source = source,
        })
        state.takes[item] = state.takes[item] or {}
        state.takes[item][#state.takes[item] + 1] = take
        return take
    end

    function state.add_source()
        return register(userdata(), {kind = "source", native = "PCM_source*"})
    end

    function state.add_accessor()
        return register(userdata(), {kind = "accessor", native = "AudioAccessor*", destroyed = 0})
    end

    function state.set_guid(value, guid)
        local metadata = state.objects[value]
        assert(metadata, "unknown fake object")
        metadata.guid = guid
    end

    function state.set_project(value, project)
        local metadata = state.objects[value]
        assert(metadata, "unknown fake object")
        metadata.project = project.pointer
    end

    function state.object(value)
        return state.objects[value]
    end

    function state.set_ext(section, key, value)
        state.ext[section] = state.ext[section] or {}
        state.ext[section][key] = value
    end

    function state.get_ext(section, key)
        return state.ext[section] and state.ext[section][key] or ""
    end

    function reaper.genGuid()
        return next_guid(state)
    end

    function reaper.ValidatePtr2(project, value, native)
        local metadata = state.objects[value]
        return metadata ~= nil and metadata.project == project and metadata.native == native
    end

    function reaper.GetMasterTrack(project)
        for _, candidate in ipairs(state.projects) do
            if candidate.pointer == project then return candidate.master end
        end
    end

    function reaper.GetTrackGUID(track)
        local metadata = state.objects[track]
        return metadata and metadata.guid or nil
    end

    function reaper.GetTrack(project, index)
        local tracks = state.tracks[project]
        return tracks and tracks[index + 1] or nil
    end

    function reaper.CountTracks(project)
        return state.tracks[project] and #state.tracks[project] or 0
    end

    function reaper.GetMediaItem(project, index)
        local items = state.items[project]
        return items and items[index + 1] or nil
    end

    function reaper.CountMediaItems(project)
        return state.items[project] and #state.items[project] or 0
    end

    function reaper.GetTake(item, index)
        local takes = state.takes[item]
        return takes and takes[index + 1] or nil
    end

    function reaper.CountTakes(item)
        return state.takes[item] and #state.takes[item] or 0
    end

    function reaper.GetMediaItemTake_Item(take)
        local metadata = state.objects[take]
        return metadata and metadata.parent_item or nil
    end

    function reaper.GetMediaItemTake_Source(take)
        local metadata = state.objects[take]
        return metadata and metadata.source or nil
    end

    function reaper.TakeIsMIDI(take)
        local metadata = state.objects[take]
        return metadata and metadata.midi == true or false
    end

    local function string_guid(value)
        local metadata = state.objects[value]
        return true, metadata and metadata.guid or nil
    end

    reaper.GetSetMediaItemInfo_String = string_guid
    reaper.GetSetMediaItemTakeInfo_String = string_guid
    reaper.GetSetEnvelopeInfo_String = string_guid

    function reaper.EnumProjects(index, path)
        if index == -1 then
            local active = state.active_project
            return active and active.pointer or nil, active and active.path or (path or "")
        end
        local project = state.projects[index + 1]
        if not project then return nil end
        return project.pointer, project.path or (path or "")
    end

    function reaper.SelectProjectInstance(project)
        for _, candidate in ipairs(state.projects) do
            candidate.active = candidate.pointer == project
            if candidate.active then state.active_project = candidate end
        end
    end

    function reaper.GetProjectName(project)
        for _, candidate in ipairs(state.projects) do
            if candidate.pointer == project then return candidate.path or candidate.id end
        end
        return ""
    end

    function reaper.GetProjectStateChangeCount()
        return state.project_change_count
    end

    function reaper.GetAppVersion()
        return "offline-fixture"
    end

    function reaper.GetOS()
        return "macOS"
    end

    function reaper.GetResourcePath()
        return os.getenv("MCP_REAPER_TEST_SPOOL") or "/tmp/mcp-reaper-provider-fixture"
    end

    function reaper.ShowConsoleMsg(text)
        state.logs[#state.logs + 1] = tostring(text)
    end

    function reaper.time_precise()
        state.time = state.time + 0.001
        return state.time
    end

    function reaper.GetExtState(section, key)
        return state.get_ext(section, key)
    end

    function reaper.SetExtState(section, key, value)
        state.set_ext(section, key, value)
    end

    function reaper.DeleteExtState(section, key)
        if state.ext[section] then state.ext[section][key] = nil end
    end

    function reaper.defer(callback)
        state.deferred[#state.deferred + 1] = callback
    end

    function reaper.runloop(callback)
        state.deferred[#state.deferred + 1] = callback
    end

    function reaper.atexit(callback)
        state.exits[#state.exits + 1] = callback
    end

    function reaper.set_action_options(flags)
        state.action_options = flags
        return true
    end

    function reaper.get_action_context()
        return nil, nil, state.action_context[1], state.action_context[2]
    end

    function reaper.SectionFromUniqueID(id)
        if state.unavailable_sections[id] then return nil end
        return "fixture-section-" .. tostring(id)
    end

    function reaper.kbd_getTextFromCmd(command)
        return state.action_names[command] or ("Fixture action " .. tostring(command))
    end

    function reaper.GetToggleCommandStateEx(_section, command)
        return state.toggle_states[command] or -1
    end

    function reaper.NamedCommandLookup(name)
        return state.named_commands and state.named_commands[name] or 0
    end

    function reaper.ReverseNamedCommandLookup(command)
        for name, value in pairs(state.named_commands or {}) do
            if value == command then return name:gsub("^_", "") end
        end
        return nil
    end

    function reaper.Main_OnCommandEx(command, _mode, project)
        state.main_dispatches[#state.main_dispatches + 1] = {command = command, project = project}
    end

    function reaper.Main_OnCommand(command, _mode)
        state.main_dispatches[#state.main_dispatches + 1] = {command = command}
    end

    function reaper.MIDIEditor_OnCommand(window, command)
        state.midi_dispatches[#state.midi_dispatches + 1] = {window = window, command = command}
        return true
    end

    function reaper.JS_Window_OnCommand(window, command)
        state.js_dispatches[#state.js_dispatches + 1] = {window = window, command = command}
        return true
    end

    function reaper.MIDIEditor_GetActive()
        return state.midi_editor
    end

    function reaper.MIDIEditor_GetTake(editor)
        return state.objects[editor] and state.objects[editor].take or nil
    end

    function reaper.MIDIEditor_GetMode(editor)
        return state.objects[editor] and state.objects[editor].mode or 0
    end

    function reaper.GetMainHwnd()
        return state.main_window
    end

    function reaper.LocalizeString(value)
        return value
    end

    function reaper.GetMousePosition()
        return 0, 0
    end

    function reaper.GetCursorContext2()
        return 0
    end

    function reaper.CountSelectedTracks2()
        return 0
    end

    function reaper.CountSelectedMediaItems()
        return 0
    end

    function reaper.GetSet_ArrangeView2()
        return 0, 1
    end

    function reaper.DestroyAudioAccessor(accessor)
        local metadata = state.objects[accessor]
        if metadata then metadata.destroyed = metadata.destroyed + 1 end
        state.destroyed_accessors = (state.destroyed_accessors or 0) + 1
        if metadata and metadata.throw_on_destroy then error("fixture destructor failure", 0) end
    end

    function reaper.EnumerateFiles()
        return nil
    end

    function reaper.EnumerateSubdirectories()
        return nil
    end

    function reaper.RecursiveCreateDirectory(path)
        if package.config:sub(1, 1) == "\\" then
            local native = path:gsub("/", "\\")
            local quoted = '"' .. native:gsub('"', '""') .. '"'
            local ok = os.execute("cmd.exe /D /C mkdir " .. quoted .. " >NUL 2>NUL")
            return ok == true or ok == 0
        end
        local quoted = "'" .. path:gsub("'", "'\\''") .. "'"
        local ok = os.execute("mkdir -p -- " .. quoted .. " 2>/dev/null")
        return ok == true or ok == 0
    end

    function reaper.file_exists()
        return false
    end

    return reaper, state
end

return fake
