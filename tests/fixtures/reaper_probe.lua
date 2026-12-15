local scratch = assert(os.getenv("MCP_REAPER_PROBE_DIR"))
local separator = package.config:sub(1, 1)

local function path(name)
    return scratch .. separator .. name
end

local function publish(name, content)
    local temporary = path(name .. ".tmp")
    local file = assert(io.open(temporary, "wb"))
    assert(file:write(content))
    assert(file:close())
    assert(os.rename(temporary, path(name)))
end

local function seed_project(project)
    assert(reaper.EnumProjects(-1) == project, "The verified test project is no longer active")
    assert(reaper.CountTracks(project) == 0, "The test project must start empty")
    assert(reaper.SetTempoTimeSigMarker(project, -1, 0, -1, -1, 120, 7, 8, false))
    reaper.InsertTrackAtIndex(0, false)
    local track = assert(reaper.GetTrack(project, 0))
    assert(reaper.GetSetMediaTrackInfo_String(track, "P_NAME", "Synth Δ 漢字", true))

    local function snapshot()
        local item_count = reaper.CountTrackMediaItems(track)
        local rows = { tostring(item_count) }
        for index = 0, item_count - 1 do
            local item = reaper.GetTrackMediaItem(track, index)
            local take = assert(reaper.GetActiveTake(item))
            assert(reaper.TakeIsMIDI(take))
            local position = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
            local length = reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
            local _, guid = reaper.GetSetMediaItemInfo_String(item, "GUID", "", false)
            local _, note_count = reaper.MIDI_CountEvts(take)
            rows[#rows + 1] = table.concat({
                guid, position, length, reaper.TimeMap2_timeToQN(project, position), note_count,
            }, "\t")
            for note_index = 0, note_count - 1 do
                local ok, _, _, start_ppq, end_ppq, channel, pitch, velocity = reaper.MIDI_GetNote(take, note_index)
                assert(ok)
                rows[#rows + 1] = table.concat({
                    pitch, velocity, channel + 1,
                    reaper.MIDI_GetProjQNFromPPQPos(take, start_ppq),
                    reaper.MIDI_GetProjQNFromPPQPos(take, end_ppq),
                }, "\t")
            end
        end
        publish("snapshot", table.concat(rows, "\n"))
    end

    local function poll()
        if os.remove(path("snapshot.request")) then
            snapshot()
        end
        reaper.defer(poll)
    end
    poll()
    return reaper.GetTrackGUID(track)
end

local config = ...
if type(config) ~= "table" then
    -- The older standalone MIDI smoke test supplies its own private fixture paths.
    local project, project_file = reaper.EnumProjects(-1, "")
    local function normalized(value)
        if separator == "\\" then return value:gsub("\\", "/"):lower() end
        return value:gsub("^/private/var/", "/var/")
    end
    assert(normalized(reaper.get_ini_file()) == normalized(path("reaper.ini"))
        and normalized(reaper.GetResourcePath()) == normalized(scratch)
        and normalized(project_file) == normalized(path("MCP test.rpp")),
        "The standalone probe is outside its disposable profile or project")
    publish("ready", seed_project(project))
    return
end

local json = assert(loadfile(config.json))()

local function read_json(filename)
    local file = io.open(filename, "rb")
    if not file then return nil end
    local bytes = file:read(16385)
    file:close()
    assert(bytes and #bytes <= 16384, "Invalid startup handshake size")
    local value = json.decode(bytes)
    assert(json.is_object(value), "Invalid startup handshake")
    return value
end

local function process_id()
    if separator == "\\" then
        -- Lua's Windows popen may insert cmd.exe. Inspect only this helper's
        -- local ancestry; the launcher checks the resulting PID against its handle.
        local command = [[powershell.exe -NoProfile -NonInteractive -Command "$self = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $PID) -ErrorAction Stop; $parent = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $self.ParentProcessId) -ErrorAction Stop; if ($parent.Name -eq 'cmd.exe') { [Console]::Write($parent.ParentProcessId) } else { [Console]::Write($self.ParentProcessId) }"]]
        local pipe = assert(io.popen(command, "r"))
        local pid = pipe:read(32)
        assert(pipe:close())
        return pid and pid:match("^(%d+)$")
    end
    local file = io.open("/proc/self/stat", "rb")
    if file then
        local bytes = file:read(4096)
        file:close()
        return bytes and bytes:match("^(%d+) ")
    end
    local pipe = assert(io.popen([[printf '%s' "$PPID"]], "r"))
    local pid = pipe:read(32)
    assert(pipe:close())
    return pid and pid:match("^(%d+)$")
end

local function report_error(fn)
    local ok, problem = xpcall(fn, debug.traceback)
    if not ok then publish("startup-error", config.nonce .. "\n" .. tostring(problem)) end
end

report_error(function()
    publish("bootstrap-started", config.nonce)
    local project, project_file = reaper.EnumProjects(-1, "")
    local ini, resource = reaper.get_ini_file(), reaper.GetResourcePath()
    local pid = assert(process_id(), "Could not read the startup host process identity")
    assert(project and project_file ~= "" and ini ~= "" and resource ~= "", "Missing startup host identity")
    local master = assert(reaper.GetMasterTrack(project), "The startup project has no master track")
    local master_guid = reaper.GetTrackGUID(master)
    publish("host-identity.json", json.encode({
        nonce = config.nonce, process_id = pid, ini = ini, resource = resource, project = project_file,
    }))

    local function verify_active()
        local active, active_file = reaper.EnumProjects(-1, "")
        assert(active == project and active_file == project_file
            and reaper.GetMasterTrack(active) == master and reaper.GetTrackGUID(master) == master_guid
            and reaper.get_ini_file() == ini and reaper.GetResourcePath() == resource,
            "The startup host changed its active project or profile")
    end

    local function await_approval(filename, authorized)
        local function poll()
            report_error(function()
                local approval = read_json(path(filename))
                if not approval then reaper.defer(poll); return end
                assert(approval.nonce == config.nonce and approval.process_id == pid,
                    "Startup approval does not match this launch")
                verify_active()
                authorized(approval)
            end)
        end
        poll()
    end

    await_approval("host-approval.json", function()
        dofile(config.bridge)
        local instance = reaper.GetExtState("mcp-reaper-bridge", "instance-id")
        assert(#instance == 32 and instance:match("^[0-9a-f]+$"), "Missing startup bridge instance")
        local manifest_path = config.spool .. separator .. "instances" .. separator .. instance .. ".json"
        local function manifest()
            local record = read_json(manifest_path)
            if not record and separator == "\\" then return nil end
            assert(record, "Missing startup bridge manifest")
            assert(record.instance_id == instance and (separator == "\\" or record.process_id == pid)
                and #record.session_id == 32 and record.session_id:match("^[0-9a-f]+$"),
                "The startup bridge manifest does not describe this host")
            return record
        end
        local initial = assert(manifest(), "Missing initial startup bridge manifest")
        publish("host-bridge.json", json.encode({
            nonce = config.nonce, instance_id = instance, session_id = initial.session_id, process_id = pid,
        }))

        local function verify_fixture(approval)
            local current = manifest()
            -- A Windows heartbeat can briefly hold the manifest exclusively.
            -- Retry on a deferred turn within the launcher's startup deadline.
            if not current then
                reaper.defer(function() await_approval("fixture-approval.json", verify_fixture) end)
                return
            end
            assert(approval.instance_id == instance and current.session_id == initial.session_id
                and current.process_start == initial.process_start
                and current.process_start_kind == initial.process_start_kind
                and approval.session_id == initial.session_id and #approval.project_id == 32,
                "Fixture approval does not match the startup bridge")
            publish("probe-started", config.nonce)
            approval.track_guid = seed_project(project)
            for _, script in ipairs(config.fixtures) do
                verify_active()
                assert(loadfile(script))(project)
            end
            publish("ready", json.encode(approval))
        end
        await_approval("fixture-approval.json", verify_fixture)
    end)
end)
