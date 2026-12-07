-- Offline job-retention driver for scripts/test-job-retention.py.
--
-- It loads the shipped Lua runtime and runtime store with a minimal fake REAPER
-- boundary. It uses the production store.write_job/remove_job/job_artifact_pending
-- API and the production runtime forget/prune paths. No retention decision is
-- reimplemented here.
local here = arg and arg[0] or ""
local root = here:match("^(.*)/tests/fixtures/job%-retention/driver%.lua$")
if not root then
    io.stderr:write("driver.lua must run from the repository tree\n")
    os.exit(2)
end
local BRIDGE = root .. "/bridge"
package.path = BRIDGE .. "/?.lua;" .. package.path
local json = dofile(BRIDGE .. "/mcp_reaper_json.lua")

local function fail(message) error(message, 0) end
local function check(value, message) if not value then fail(message or "check failed") end end
local function quote(path) return "'" .. path:gsub("'", "'\\''") .. "'" end
local function shell(command)
    local ok, kind, code = os.execute(command)
    return ok == true or ok == 0 or code == 0
end
local function exists(path) return shell("test -e " .. quote(path)) end
local function directory_exists(path) return shell("test -d " .. quote(path)) end
local function mkdir(path) check(shell("umask 077; mkdir -p -- " .. quote(path)), "mkdir: " .. path) end
local function read(path)
    local file = io.open(path, "rb")
    if not file then return nil end
    local value = file:read("*a")
    file:close()
    return value
end
local function write(path, value, mode)
    local file = assert(io.open(path, "wb"))
    file:write(value)
    file:close()
    if mode then shell("chmod " .. mode .. " " .. quote(path)) end
end

local options = {}
local index = 1
while index <= #arg do
    local name = arg[index]
    if name:sub(1, 2) == "--" and arg[index + 1] then
        options[name:sub(3)] = arg[index + 1]
        index = index + 2
    else
        index = index + 1
    end
end
local root_directory = assert(options.root, "missing --root")
local scenario = assert(options.scenario, "missing --scenario")
local result_path = assert(options.result, "missing --result")
local instance_id = options.instance or ("1"):rep(32)
local session_id = options.session or ("2"):rep(32)
local project_id = options.project or ("3"):rep(32)

local guids = {}
local function new_guid()
    local n = (#guids + 1)
    guids[n] = true
    local value = string.format("%032x", n)
    return "{" .. value:sub(1, 8) .. "-" .. value:sub(9, 12) .. "-" .. value:sub(13, 16)
        .. "-" .. value:sub(17, 20) .. "-" .. value:sub(21, 32) .. "}"
end
local function new_id()
    return (new_guid():lower():gsub("[^0-9a-f]", ""))
end

local enumerations = {}
local function list(path)
    local rows = {}
    local pipe = io.popen("ls -1A " .. quote(path) .. " 2>/dev/null", "r")
    if pipe then
        for name in pipe:lines() do rows[#rows + 1] = {name = name, directory = false} end
        pipe:close()
    end
    return rows
end
local function enumerate_kind(path, index, directories)
    if index == -1 then enumerations[path] = nil; return end
    local rows = enumerations[path]
    if not rows then rows = list(path); enumerations[path] = rows end
    local seen = 0
    for _, row in ipairs(rows) do
        if row.directory == directories then
            if seen == index then return row.name end
            seen = seen + 1
        end
    end
end

local track_guid = "{b0000000-0000-0000-0000-000000000000}"
local master_guid = "{d0000000-0000-0000-0000-000000000000}"
local fixed_instance = instance_id
local ext_state = {}

reaper = {
    genGuid = new_guid,
    GetExtState = function(section, key)
        if key == "instance-id" then return fixed_instance end
        return ext_state[section] and ext_state[section][key] or ""
    end,
    SetExtState = function(section, key, value)
        ext_state[section] = ext_state[section] or {}
        ext_state[section][key] = value
        return true
    end,
    GetAppVersion = function() return "7.0-test" end,
    GetOS = function() return "macOS arm64" end,
    GetResourcePath = function() return root_directory .. "/resources" end,
    get_ini_file = function() return root_directory .. "/reaper.ini" end,
    RecursiveCreateDirectory = function(path) mkdir(path); return 1 end,
    file_exists = exists,
    EnumerateFiles = function(path, index) return enumerate_kind(path, index, false) end,
    EnumerateSubdirectories = function(path, index) return enumerate_kind(path, index, true) end,
    EnumProjects = function(index) if index == -1 or index == 0 then return "project", "/tmp/test.rpp" end end,
    SelectProjectInstance = function() return true end,
    GetPlayStateEx = function() return 0 end,
    GetMasterTrack = function() return "master" end,
    GetTrackGUID = function(track) return track == "master" and master_guid or track_guid end,
    GetProjectName = function() return "Job retention test" end,
    GetProjectStateChangeCount = function() return 0 end,
    time_precise = function() return os.clock() end,
    ShowConsoleMsg = function() end,
    CountTracks = function() return 0 end,
    CountMediaItems = function() return 0 end,
    CountTakes = function() return 0 end,
    TakeIsMIDI = function() return false end,
    GetMediaItemTake_Source = function() return {} end,
    GetSetMediaItemInfo_String = function() return false, "" end,
    GetSetMediaItemTakeInfo_String = function() return false, "" end,
    GetMainHwnd = function() return {} end,
    LocalizeString = function(value) return value end,
    SectionFromUniqueID = function(id) return {id = id} end,
    kbd_getTextFromCmd = function() return "action" end,
    GetToggleCommandStateEx = function() return 0 end,
    MIDIEditor_GetActive = function() return nil end,
    MIDIEditor_GetTake = function() return nil end,
    MIDIEditor_GetMode = function() return 0 end,
    ValidatePtr2 = function() return true end,
    GetAudioAccessorSamples = function() return 1 end,
    GetAudioAccessorStartTime = function() return 0 end,
    GetAudioAccessorEndTime = function() return 1 end,
    CreateTrackAudioAccessor = function() return {} end,
    CreateTakeAudioAccessor = function() return {} end,
    DestroyAudioAccessor = function() end,
    AudioAccessorStateChanged = function() return false end,
}

local guid_pattern = "^{" .. ("%x"):rep(8) .. ("%-" .. ("%x"):rep(4)):rep(3)
    .. "%-" .. ("%x"):rep(12) .. "}$"
local common = assert(loadfile(BRIDGE .. "/mcp_reaper_track_common.lua"))(json, check, guid_pattern)
local runtime = assert(loadfile(BRIDGE .. "/mcp_reaper_runtime.lua"))(
    json, check, common, root_directory, BRIDGE .. "/")
instance_id = runtime.instance_id
session_id = runtime.session_id
local runtime_project_id = runtime.project_id("project")
local store = assert(loadfile(BRIDGE .. "/mcp_reaper_runtime_store.lua"))(
    json, check, root_directory, instance_id, session_id, true)
check(store.heartbeat(false), "instance heartbeat publish failed")

local function owner(record)
    return {instance_id = instance_id, session_id = session_id, project_id = project_id,
        job_id = record.job_id}
end
local function job_record(id, state, artifact_ids, created)
    local record = {
        job_id = id, instance_id = instance_id, session_id = session_id,
        project_id = project_id, state = state, log = "", log_truncated = false,
        wire_version = 1, created_unix_ms = created or (os.time() * 1000),
        updated_unix_ms = os.time() * 1000,
    }
    if artifact_ids then
        record.artifact_producer = {version = 1, kind = "binary",
            artifact_ids = json.array(artifact_ids)}
    end
    return record
end
local function artifact_dir(id)
    return store.artifact_directory(id)
end
local function artifact_record(id, state, record)
    if state == "retired" then
        return {version = 1, state = "retired", artifact_id = id,
            owner = owner(record), retired_unix_ms = os.time() * 1000, reason = "expired"}
    end
    return {version = 1, state = "ready", artifact = {
        version = 1, artifact_id = id, owner = owner(record),
        created_unix_ms = os.time() * 1000, expires_unix_ms = os.time() * 1000 + 3600000,
        byte_count = 0, sha256 = ("0"):rep(64),
        format = {kind = "binary", media_type = "application/octet-stream"},
    }, leases = json.array()}
end
local function write_sidecar(record, state, ids)
    local sidecar = {version = 1, job_id = record.job_id, instance_id = instance_id,
        session_id = session_id, project_id = project_id, state = state}
    if ids and #ids > 0 then
        sidecar.artifact = {artifact_id = ids[1]}
    else
        sidecar.artifact_error = {code = "cancelled", message = "terminal"}
    end
    check(store.publish_bytes(store.job_sidecar_path(record), json.encode(sidecar), 65536, true),
        "could not write sidecar")
    return sidecar
end
local function write_job(record)
    check(store.write_job(record), "could not write job journal")
end
local function evidence(record)
    return store.job_artifact_evidence(record)
end
local function forget(record)
    local ok, value = pcall(runtime.handlers.forget_job, {job_id = record.job_id})
    return ok, value
end
local function report(value)
    local file = assert(io.open(result_path, "wb"))
    file:write(json.encode(value))
    file:close()
end

local function deep_equal(left, right)
    if left == right then return true end
    if type(left) ~= "table" or type(right) ~= "table"
        or json.is_array(left) ~= json.is_array(right) then return false end
    for key, value in pairs(left) do if not deep_equal(value, right[key]) then return false end end
    for key in pairs(right) do if left[key] == nil then return false end end
    return true
end

local edit_directory = store.directory .. "/edit-requests"
local function edit_apply(id, blob)
    local dispatch_calls = 0
    local function dispatch()
        dispatch_calls = dispatch_calls + 1
        if blob then return {blob = blob} end
        return {value = "ok"}
    end
    local ok, value = pcall(runtime.apply_edit_request, {
        request_id = id,
        steps = json.array({{tool = "set_track_property", namespace = "track_json", arguments = {}}}),
    }, {instance_id = instance_id, project_id = runtime_project_id}, dispatch)
    return ok, value, dispatch_calls
end
local function server_time()
    return os.time()
end
local function file_exists(path) return shell("test -f " .. quote(path)) end
local function edit_files(id)
    local base = edit_directory .. "/edit-" .. id:lower()
    return base .. ".started.json", base .. ".outcome.json"
end
local function write_journal_file(name, value)
    mkdir(edit_directory)
    write(edit_directory .. "/" .. name, json.encode(value), "600")
end
local function truth(path)
    return exists(path)
end

local function base_job_key(n)
    return string.format("%032x", n or 1)
end
local function artifact_id(n)
    return "art1_" .. string.format("%032x", n or 1)
end
local function write_artifact_file(path, value)
    mkdir(path)
    write(path .. "/" .. value.name or "mystery.bin", value.content or "mystery", "600")
end

local ok, result = pcall(function()
    local now = os.time() * 1000
    local id = instance_id .. "-" .. base_job_key(1)
    local artifact = artifact_id(1)
    local record = job_record(id, "completed", {artifact}, now)
    local value = {scenario = scenario, instance_id = instance_id, session_id = session_id,
        job_id = id, artifact_id = artifact}
    local cleanup

    if scenario == "edit_replay" then
        local real_time = os.time
        local first_ok, first_value, first_calls = edit_apply("replay")
        local replay_ok, replay_value, replay_calls = edit_apply("replay")
        os.time = real_time
        value.first_ok, value.replay_ok = first_ok, replay_ok
        value.first_calls, value.replay_calls = first_calls, replay_calls
        value.first_state = first_ok and first_value.state or tostring(first_value)
        value.replay_state = replay_ok and replay_value.state or tostring(replay_value)
        value.first_result = first_ok and first_value or nil
        value.replay_result = replay_ok and replay_value or nil
        value.same = first_ok and replay_ok and deep_equal(first_value, replay_value)
    elseif scenario == "edit_retention" then
        local real_time = os.time
        local now = real_time()
        local first_ok, first_value = edit_apply("retention")
        check(first_ok, tostring(first_value))
        local started_path, outcome_path = edit_files("retention")
        value.journal_fields = false
        local outcome = store.read_record(outcome_path)
        if outcome then
            value.journal_fields = type(outcome.journal_version) == "number"
                and type(outcome.journal_updated_unix_ms) == "number"
        end
        os.time = function() return now + 23 * 60 * 60 end
        local early_ok, early_value = edit_apply("retention-early")
        value.early_ok = early_ok
        value.early_started = file_exists(started_path)
        value.early_outcome = file_exists(outcome_path)
        os.time = function() return now + 25 * 60 * 60 end
        local late_ok, late_value = edit_apply("retention-late")
        value.late_ok = late_ok
        value.late_started = file_exists(started_path)
        value.late_outcome = file_exists(outcome_path)
        os.time = real_time
        local startup_ok, startup_value = edit_apply("retention-startup")
        check(startup_ok, tostring(startup_value))
        local startup_started, startup_outcome = edit_files("retention-startup")
        os.time = function() return real_time() + 25 * 60 * 60 end
        -- Reload the production runtime; its edit-request module performs the
        -- startup maintenance pass before any new admission.
        local reloaded = assert(loadfile(BRIDGE .. "/mcp_reaper_runtime.lua"))(
            json, check, common, root_directory, BRIDGE .. "/")
        value.startup_changed_generation = reloaded.session_id ~= session_id
        value.startup_started = file_exists(startup_started)
        value.startup_outcome = file_exists(startup_outcome)
        os.time = real_time
    elseif scenario == "edit_count_admission" then
        local accepted, refused, refused_calls, last_error = 0, false, 0, nil
        for index = 1, 600 do
            local ok, value, calls = edit_apply("count" .. index)
            if ok then
                accepted = accepted + 1
            else
                refused, refused_calls, last_error = true, calls, tostring(value)
                break
            end
        end
        value.accepted, value.refused, value.refused_calls, value.detail = accepted, refused, refused_calls, last_error
    elseif scenario == "edit_byte_admission" then
        mkdir(edit_directory)
        local sparse = edit_directory .. "/edit-sparse.started.json"
        local file = assert(io.open(sparse, "wb"))
        file:seek("set", 127 * 1024 * 1024 - 1)
        file:write("\0")
        file:close()
        shell("chmod 600 " .. quote(sparse))
        local ok, value_result, calls = edit_apply("after-sparse")
        value.accepted = 0
        value.refused = not ok
        value.refused_calls = calls
        value.detail = not ok and tostring(value_result) or nil
        value.sparse_bytes = 127 * 1024 * 1024
    elseif scenario == "edit_pinned_malformed" then
        mkdir(edit_directory)
        for index = 1, 512 do
            write(edit_directory .. "/edit-malformed" .. index .. ".started.json", "{not-json", "600")
        end
        local ok, value_result, calls = edit_apply("after-malformed")
        value.files = 512
        value.refused = not ok
        value.dispatch_calls = calls
        value.detail = not ok and tostring(value_result) or nil
    elseif scenario == "edit_unresolved_live" then
        local real_time = os.time
        local now = real_time()
        write_journal_file("edit-unresolved.started.json", {
            request_id = "unresolved", journal_version = 1,
            journal_created_unix_ms = (now - 25 * 60 * 60) * 1000,
            journal_updated_unix_ms = (now - 25 * 60 * 60) * 1000,
        })
        write_journal_file("edit-live.started.json", {
            request_id = "live", journal_version = 1,
            journal_created_unix_ms = (now - 25 * 60 * 60) * 1000,
            journal_updated_unix_ms = (now - 25 * 60 * 60) * 1000,
        })
        write_journal_file("edit-live.outcome.json", {
            request_id = "live", state = "running", journal_version = 1,
            journal_created_unix_ms = (now - 25 * 60 * 60) * 1000,
            journal_updated_unix_ms = (now - 25 * 60 * 60) * 1000,
        })
        local ok, value_result = edit_apply("after-live")
        value.ok = ok
        value.detail = not ok and tostring(value_result) or nil
        value.unresolved_started = file_exists(edit_directory .. "/edit-unresolved.started.json")
        value.live_started = file_exists(edit_directory .. "/edit-live.started.json")
        value.live_outcome = file_exists(edit_directory .. "/edit-live.outcome.json")
        os.time = real_time
    elseif scenario == "edit_foreign_terminal" then
        local real_time = os.time
        local now = real_time()
        write_journal_file("edit-foreign.started.json", {
            request_id = "not-this-owner", session_id = ("f"):rep(32), journal_version = 1,
            journal_created_unix_ms = (now - 25 * 60 * 60) * 1000,
            journal_updated_unix_ms = (now - 25 * 60 * 60) * 1000,
        })
        write_journal_file("edit-foreign.outcome.json", {
            request_id = "not-this-owner", state = "completed", session_id = ("f"):rep(32),
            journal_version = 1,
            journal_created_unix_ms = (now - 25 * 60 * 60) * 1000,
            journal_updated_unix_ms = (now - 25 * 60 * 60) * 1000,
        })
        os.time = function() return now + 25 * 60 * 60 end
        local ok, value_result = edit_apply("after-foreign")
        value.ok = ok
        value.detail = not ok and tostring(value_result) or nil
        value.foreign_started = file_exists(edit_directory .. "/edit-foreign.started.json")
        value.foreign_outcome = file_exists(edit_directory .. "/edit-foreign.outcome.json")
        os.time = real_time
    elseif scenario == "unknown_only" then
        write_job(record)
        write_sidecar(record, "completed", {artifact})
        write_artifact_file(artifact_dir(artifact), {name = "mystery.bin", content = "mystery"})
    elseif scenario == "malformed_record" then
        write_job(record)
        write_sidecar(record, "completed", {artifact})
        mkdir(artifact_dir(artifact))
        write(artifact_dir(artifact) .. "/record.json", "{not-json", "600")
    elseif scenario == "foreign_owner" then
        write_job(record)
        write_sidecar(record, "completed", {artifact})
        mkdir(artifact_dir(artifact))
        local foreign = artifact_record(artifact, "ready", record)
        foreign.artifact.owner.project_id = ("f"):rep(32)
        write(artifact_dir(artifact) .. "/record.json", json.encode(foreign), "600")
    elseif scenario == "ready_with_unknown" then
        write_job(record)
        write_sidecar(record, "completed", {artifact})
        mkdir(artifact_dir(artifact))
        write(artifact_dir(artifact) .. "/record.json", json.encode(artifact_record(artifact, "ready", record)), "600")
        write(artifact_dir(artifact) .. "/mystery.bin", "mystery", "600")
    elseif scenario == "ready_clean" or scenario == "retired_clean" then
        write_job(record)
        write_sidecar(record, "completed", {artifact})
        mkdir(artifact_dir(artifact))
        local state = scenario == "ready_clean" and "ready" or "retired"
        write(artifact_dir(artifact) .. "/record.json", json.encode(artifact_record(artifact, state, record)), "600")
        value.expect_state = state
    elseif scenario == "completed_staging" or scenario == "failed_staging" then
        write_job(record)
        write_sidecar(record, scenario == "completed_staging" and "completed" or "failed", {artifact})
        mkdir(artifact_dir(artifact))
        write(artifact_dir(artifact) .. "/reservation.json", json.encode({version = 1, state = "reserving"}), "600")
        write(artifact_dir(artifact) .. "/payload", "staged", "600")
        cleanup = function()
            os.remove(artifact_dir(artifact) .. "/reservation.json")
            os.remove(artifact_dir(artifact) .. "/payload")
            os.remove(artifact_dir(artifact))
        end
    elseif scenario == "absent_sidecar" then
        write_job(record)
        write_sidecar(record, "completed", {artifact})
    elseif scenario == "unknown_long" then
        write_job(record)
        write_sidecar(record, "completed", {artifact})
        mkdir(artifact_dir(artifact))
        write(artifact_dir(artifact) .. "/" .. string.rep("x", 220) .. ".bin", "mystery", "600")
    elseif scenario == "unreadable" then
        write_job(record)
        write_sidecar(record, "completed", {artifact})
        mkdir(artifact_dir(artifact))
        write(artifact_dir(artifact) .. "/record.json", json.encode(artifact_record(artifact, "ready", record)), "600")
        shell("chmod 000 " .. quote(artifact_dir(artifact)))
        value.unreadable_proven = not shell("test -r " .. quote(artifact_dir(artifact))
            .. " && test -x " .. quote(artifact_dir(artifact)))
        value.evidence = evidence(record)
        value.pending = store.job_artifact_pending(record)
        local forgot, forget_value = forget(record)
        value.forget_ok = forgot
        value.forget_error = not forgot and tostring(forget_value) or nil
        value.job_exists = truth(store.job_sidecar_path(record):gsub("%.mcp%-artifact%.json$", ".json"))
        value.sidecar_exists = truth(store.job_sidecar_path(record))
        shell("chmod 700 " .. quote(artifact_dir(artifact)))
        os.remove(artifact_dir(artifact) .. "/record.json")
        os.remove(artifact_dir(artifact))
        report(value)
        return
    elseif scenario == "prune_pending" then
        for index = 1, 63 do
            local ordinary = job_record(instance_id .. "-" .. base_job_key(100 + index),
                "completed", nil, now - (100 + index))
            write_job(ordinary)
        end
        local pending_records = {}
        for index = 1, 2 do
            local pending_id = instance_id .. "-" .. base_job_key(200 + index)
            local pending_artifact = artifact_id(200 + index)
            local pending_record = job_record(pending_id, "completed", {pending_artifact}, now - index)
            write_job(pending_record)
            write_sidecar(pending_record, "completed", {pending_artifact})
            mkdir(artifact_dir(pending_artifact))
            write(artifact_dir(pending_artifact) .. "/mystery.bin", "mystery", "600")
            pending_records[#pending_records + 1] = pending_record
        end
        local before = #store.jobs(true)
        local started, started_value = pcall(runtime.handlers.start_lua_job,
            {source = "return 1", source_name = "retention prune"})
        value.start_ok = started
        value.start_error = not started and tostring(started_value) or nil
        value.before = before
        value.after = #store.jobs(true)
        value.pending_retained = true
        for _, pending_record in ipairs(pending_records) do
            if not truth(store.job_sidecar_path(pending_record)) then value.pending_retained = false end
        end
        value.removed_ordinary = before - value.after + (started and 1 or 0)
        report(value)
        return
    elseif scenario == "writer_job" then
        local started, started_value = pcall(runtime.handlers.start_lua_job, {
            source = [[
                local id = mcp.artifact_begin(8)
                mcp.artifact_append(id, "AAAAAAAA")
                return mcp.artifact_finish(id)
            ]], source_name = "retention writer",
        })
        check(started, tostring(started_value))
        local writer_id = started_value.job.job_id
        for _ = 1, 50 do
            runtime.tick()
            local current = store.read_job(writer_id)
            if current and store.terminal[current.state] then break end
        end
        local writer_record = store.read_job(writer_id)
        check(writer_record, "writer job record missing")
        value.writer_state = writer_record.state
        value.pending_before = store.job_artifact_pending(writer_record)
        local forgot, forget_value = forget(writer_record)
        value.forget_before = forgot
        value.forget_before_error = not forgot and tostring(forget_value) or nil
        for _, artifact in ipairs(writer_record.artifact_producer.artifact_ids) do
            pcall(store.remove_artifact_directory, artifact)
        end
        local forgot_after, forget_after_value = forget(writer_record)
        value.pending_after = store.job_artifact_pending(writer_record)
        value.forget_after = forgot_after
        value.forget_after_error = not forgot_after and tostring(forget_after_value) or nil
        report(value)
        return
    else
        fail("unknown scenario")
    end

    value.evidence = evidence(record)
    value.pending = store.job_artifact_pending(record)
    local forgot, forget_value = forget(record)
    value.forget_ok = forgot
    value.forget_error = not forgot and tostring(forget_value) or nil
    value.job_exists = truth(store.job_sidecar_path(record):gsub("%.mcp%-artifact%.json$", ".json"))
    value.sidecar_exists = truth(store.job_sidecar_path(record))
    value.unknown_exists = truth(artifact_dir(artifact) .. "/mystery.bin")
    if scenario == "ready_clean" or scenario == "retired_clean" or scenario == "absent_sidecar" then
        value.record_exists = truth(artifact_dir(artifact) .. "/record.json")
    end
    if cleanup then
        cleanup()
        value.after_cleanup_pending = store.job_artifact_pending(store.read_job(record.job_id))
        local after_ok, after_value = forget(record)
        value.after_cleanup_forget = after_ok
        value.after_cleanup_error = not after_ok and tostring(after_value) or nil
        value.sidecar_after_cleanup = truth(store.job_sidecar_path(record))
    end
    report(value)
end)
if not ok then
    report({ok = false, scenario = scenario, error = tostring(result)})
    os.exit(1)
end
