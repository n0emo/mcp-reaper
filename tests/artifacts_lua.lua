-- Offline Lua tests for private artifact producers and bounded analysis admission.
-- Run: lua tests/artifacts_lua.lua
local ROOT = (arg and arg[0] or ""):match("^(.*)/tests/[^/]+$") or "."
local BRIDGE = ROOT .. "/bridge"
package.path = BRIDGE .. "/?.lua;" .. package.path

local function fail(message) error(message, 0) end
local function check(value, message) if not value then fail(message or "check failed") end end

local function quote(path) return "'" .. path:gsub("'", "'\\''") .. "'" end
local function shell(command)
    local ok, kind, code = os.execute(command)
    return ok == true or ok == 0 or code == 0
end
local function exists(path) return shell("test -e " .. quote(path)) end
local function write(path, bytes)
    local file = assert(io.open(path, "wb"))
    assert(file:write(bytes))
    assert(file:close())
end
local function mkdir(path) check(shell("mkdir -p -- " .. quote(path)), "mkdir failed: " .. path) end
local function read(path)
    local file = io.open(path, "rb")
    if not file then return nil end
    local value = file:read("*a")
    file:close()
    return value
end

local enumerations = {}
local function enumerate(path)
    if enumerations[path] then return enumerations[path] end
    local rows = {}
    local pipe = io.popen("ls -1Ap " .. quote(path) .. " 2>/dev/null", "r")
    if pipe then
        for name in pipe:lines() do
            local directory = name:sub(-1) == "/"
            rows[#rows + 1] = {name = directory and name:sub(1, -2) or name, directory = directory}
        end
        pipe:close()
    end
    enumerations[path] = rows
    return rows
end
local function enumerate_kind(path, index, directories)
    if index == -1 then enumerations[path] = nil; return end
    local rows = enumerate(path)
    local seen = 0
    for _, row in ipairs(rows) do
        if row.directory == directories then
            if seen == index then return row.name end
            seen = seen + 1
        end
    end
end

local ids, id_count = {}, 0
local function new_guid()
    id_count = id_count + 1
    local value = string.format("%032x", id_count)
    return "{" .. value:sub(1, 8) .. "-" .. value:sub(9, 12) .. "-" .. value:sub(13, 16)
        .. "-" .. value:sub(17, 20) .. "-" .. value:sub(21, 32) .. "}"
end

local project_guid = "{a0000000-0000-0000-0000-000000000000}"
local track_guid = "{b0000000-0000-0000-0000-000000000000}"
local take_guid = "{c0000000-0000-0000-0000-000000000000}"
local master_guid = "{d0000000-0000-0000-0000-000000000000}"
local accessor_start, accessor_end = 0, 20
local project_state_count = 0
local accessor_creates = 0
local midi_raw = string.pack("<i4BI4", 0, 0, 0) .. string.pack("<i4BI4", 0, 1, 1) .. "\144"

reaper = {
    genGuid = new_guid,
    time_precise = function() return os.clock() end,
    GetExtState = function() return "" end,
    SetExtState = function() return true end,
    GetAppVersion = function() return "7.0-test" end,
    RecursiveCreateDirectory = function(path) mkdir(path); return 1 end,
    file_exists = exists,
    EnumerateSubdirectories = function(path, index) return enumerate_kind(path, index, true) end,
    EnumerateFiles = function(path, index) return enumerate_kind(path, index, false) end,
    EnumProjects = function(index) if index == -1 or index == 0 then return "project", "/tmp/test.rpp" end end,
    GetMasterTrack = function() return "master" end,
    GetTrackGUID = function(track) return track == "master" and master_guid or track_guid end,
    GetProjectName = function() return "Artifact test" end,
    GetProjectStateChangeCount = function() return project_state_count end,
    CountMediaItems = function() return reaper.TakeIsMIDI and 1 or 0 end,
    GetMediaItem = function() return "item" end,
    CountTakes = function() return 1 end,
    GetTake = function() return "take" end,
    TakeIsMIDI = function() return false end,
    GetMediaItemTake_Source = function() return "source" end,
    GetSetMediaItemInfo_String = function() return true, project_guid end,
    GetSetMediaItemTakeInfo_String = function(take, key, value, set)
        if set then return true end
        return true, take_guid
    end,
    MIDI_GetAllEvts = function() return true, midi_raw end,
    GetAudioAccessorStartTime = function() return accessor_start end,
    GetAudioAccessorEndTime = function() return accessor_end end,
    -- The observed host advances the state counter when the accessor is
    -- destroyed, not when it is created. Reproduce that side effect so producer
    -- preparation must not destroy an accessor before job admission.
    CreateTakeAudioAccessor = function() accessor_creates = accessor_creates + 1; return "accessor" end,
    CreateTrackAudioAccessor = function() accessor_creates = accessor_creates + 1; return "accessor" end,
    DestroyAudioAccessor = function() project_state_count = project_state_count + 1 end,
    AudioAccessorStateChanged = function() return false end,
}

local json = dofile(BRIDGE .. "/mcp_reaper_json.lua")
local guid_pattern = "^{" .. ("%x"):rep(8) .. ("%-" .. ("%x"):rep(4)):rep(3)
    .. "%-" .. ("%x"):rep(12) .. "}$"
local common = assert(loadfile(BRIDGE .. "/mcp_reaper_track_common.lua"))(json, check, guid_pattern)

local real_temp = assert(io.popen("cd " .. quote(os.getenv("TMPDIR") or "/tmp/") .. " && pwd -P"))
local temp = assert(real_temp:read("*l"))
check(real_temp:close(), "could not resolve test temporary directory")
if temp:sub(-1) ~= "/" then temp = temp .. "/" end
local root = temp .. "mcp-reaper-artifacts-" .. tostring(os.time())
    .. "-" .. tostring(math.random(100000, 999999))
local instance_id = ("1"):rep(32)
local session_id = ("2"):rep(32)
local project_id = ("3"):rep(32)
local store = assert(loadfile(BRIDGE .. "/mcp_reaper_runtime_store.lua"))(
    json, check, root, instance_id, session_id, false)
local runtime = {
    session_id = session_id,
    project_id = function(pointer) check(pointer == "project", "not a project pointer"); return project_id end,
    directory = store.directory,
}
local context = {
    store = store, runtime = runtime, instance_id = instance_id, session_id = session_id,
    source_directory = BRIDGE .. "/", new_id = function() return new_guid():gsub("[{}%-]", ""):lower() end,
    target_project = function() return {pointer = "project", id = project_id} end,
    workflow_handler = function() return function() error("legacy handler unexpectedly called") end end,
}
-- Isolated handshake: the instance manifest writer must resolve its local path.
check(store.heartbeat(false), "instance heartbeat publish failed")
local manifest = json.decode(read(root .. "/instances/" .. instance_id .. ".json"))
check(manifest.instance_id == instance_id and manifest.session_id == session_id
    and manifest.artifact_worker_protocol == 1, "instance manifest shape")

-- Load the actual render module so tests exercise the production legacy
-- certificate shape rather than an enriched mock record.
local item_stub = {result = function(_, value) return value end}
assert(loadfile(BRIDGE .. "/mcp_reaper_render.lua"))(json, check, common, item_stub, runtime)
check(type(common.render_add_artifact) == "function", "render producer seam missing")

local artifacts = assert(loadfile(BRIDGE .. "/mcp_reaper_artifacts.lua"))(json, check, common, context)
local analysis = assert(loadfile(BRIDGE .. "/mcp_reaper_analysis_worker.lua"))(json, check, common, context)

local owner = {instance_id = instance_id, session_id = session_id,
    project_id = project_id, job_id = instance_id .. "-" .. ("4"):rep(32)}

-- Public artifact IDs come from exactly 128 bits of the injected source, and a
-- short/failed entropy read fails closed without falling back to job GUIDs.
local real_new_id = context.new_id
local entropy_new_id_calls = 0
context.new_id = function()
    entropy_new_id_calls = entropy_new_id_calls + 1
    return ("e"):rep(32)
end
context.artifact_random_bytes = function() return string.rep("\0", 16) end
local entropy_writer = artifacts.begin_sink("project", {
    owner = owner, reserved_bytes = 0, expected_bytes = 0,
    format = {kind = "binary", media_type = "application/octet-stream"},
})
check(entropy_writer.artifact_id == "art1_" .. ("0"):rep(32),
    "artifact ID did not use the exact 128-bit boundary")
check(entropy_writer.artifact_id ~= "art1_" .. ("e"):rep(32),
    "artifact ID fell back to the job GUID generator")
entropy_writer:abort()
entropy_new_id_calls = 0
for _, injected in ipairs({
    function() return string.rep("\0", 15) end,
    function() return nil end,
}) do
    context.artifact_random_bytes = injected
    local entropy_ok, entropy_failure = pcall(artifacts.begin_sink, "project", {
        owner = owner, reserved_bytes = 0, expected_bytes = 0,
        format = {kind = "binary", media_type = "application/octet-stream"},
    })
    check(not entropy_ok and tostring(entropy_failure):match("^ARTIFACT%[unavailable%]"),
        "entropy failure did not fail closed")
    check(entropy_new_id_calls == 0, "entropy failure fell back to the job GUID generator")
end
context.artifact_random_bytes = nil
context.new_id = real_new_id

-- Export admission returns a typed rejection before any native job starts.
local revision = common.project_revision("project")
local started_jobs = 0
runtime.start_native_job = function() started_jobs = started_jobs + 1; return {job = {job_id = owner.job_id}} end
local function admit_fixture_export()
    local now = os.time() * 1000
    local record = {
        job_id = instance_id .. "-" .. context.new_id(), instance_id = instance_id,
        session_id = session_id, project_id = project_id, state = "queued", log = "",
        log_truncated = false, wire_version = 1, created_unix_ms = now, updated_unix_ms = now,
        persistence_phase = "admitted",
    }
    check(store.write_job(record), "could not persist fixture admission")
    return {job = record}
end
runtime.register_artifact = function(job, id, kind)
    local record = assert(store.read_job(job.job_id, true))
    record.artifact_producer = {version = 1, kind = kind, artifact_ids = json.array({id})}
    record.persistence_phase = "artifact_registered"
    check(store.write_job(record), "could not persist the fixture's producer registration")
    return {version = 1, artifact_id = id, kind = kind, registered = true}
end
local admitted, rejection = pcall(artifacts.start_export, {
    expected_session_id = session_id, request_id = ("5"):rep(32), expected_revision = revision,
    source = {kind = "render", render_id = project_guid},
}, {project_id = project_id})
check(not admitted and tostring(rejection):match("^ARTIFACT%[unavailable%]"), "missing render was not typed unavailable")
check(started_jobs == 0, "a rejected export started a native job")

-- Regression: producer admission must not create an accessor (and therefore
-- must not advance the revision) before the job is admitted.
local admitted_revision = common.project_revision("project")
local admission_checked = false
runtime.start_native_job = function(_, options)
    started_jobs = started_jobs + 1
    check(options.expected_revision == admitted_revision, "job admission lost the caller revision")
    common.check_revision("project", options.expected_revision, true)
    admission_checked = true
    return admit_fixture_export()
end
local waveform_ok, waveform_failure = pcall(artifacts.start_export, {
    expected_session_id = session_id, request_id = ("6"):rep(32), expected_revision = admitted_revision,
    source = {
        kind = "waveform",
        source = {take_guid = take_guid, origin = "take_accessor_seconds"},
        start_seconds = 0, frame_count = 720000, sample_rate_hz = 48000,
        channels = 8, bins = 2048,
    },
}, {project_id = project_id})
check(waveform_ok, waveform_failure)
check(admission_checked and started_jobs == 1, "waveform admission did not reach the job")

-- A native helper acknowledgement can yield admission after the job is queued.
-- The producer must wait for binding, and a failed bind must release that wait
-- without opening an accessor or writing payload bytes.
do
    local original_start, original_register = runtime.start_native_job, runtime.register_artifact
    local original_check = common.check_revision
    for index, fail_binding in ipairs({false, true}) do
        local thread, record, reached_source
        common.check_revision = function(...)
            if coroutine.running() == thread then
                reached_source = true
                coroutine.yield("confirmed producer")
            end
            return original_check(...)
        end
        runtime.start_native_job = function(_, _, callback)
            local result = admit_fixture_export()
            record = result.job
            thread = coroutine.create(function()
                return callback({artifact_job = {record = record},
                    yield = function() coroutine.yield("binding pending") end})
            end)
            return result
        end
        runtime.register_artifact = function(job, id, kind)
            local resumed, value = coroutine.resume(thread)
            check(resumed and value == "binding pending" and not reached_source,
                "export ran while its reservation was still binding")
            if fail_binding then return {registered = false} end
            local result = original_register(job, id, kind)
            record.artifact_producer = store.read_job(job.job_id, true).artifact_producer
            return result
        end
        local admitted_ok = pcall(artifacts.start_export, {
            expected_session_id = session_id, request_id = (index == 1 and "a1" or "b2"):rep(16),
            expected_revision = common.project_revision("project"),
            source = {kind = "waveform", source = {take_guid = take_guid, origin = "take_accessor_seconds"},
                start_seconds = 0, frame_count = 48000, sample_rate_hz = 48000, channels = 1, bins = 8},
        }, {project_id = project_id})
        check(admitted_ok ~= fail_binding, "unexpected export binding outcome")
        local resumed, value = coroutine.resume(thread)
        if fail_binding then
            check(not resumed and not reached_source and tostring(value):find("request reservation", 1, true),
                "failed binding left a waiting or active producer")
        else
            check(resumed and value == "confirmed producer" and reached_source,
                "bound export did not verify ownership before entering its source")
        end
        coroutine.close(thread)
    end
    runtime.start_native_job, runtime.register_artifact = original_start, original_register
    common.check_revision = original_check
end

-- Typed admission errors: stale revision, wrong session and queue saturation
-- are domain rejections, while a matching request replays before live revision.
local stale_ok, stale_error = pcall(artifacts.start_export, {
    expected_session_id = session_id, request_id = ("7"):rep(32),
    expected_revision = "stale-revision",
    source = {kind = "render", render_id = project_guid},
}, {project_id = project_id})
check(not stale_ok and tostring(stale_error):match("^ARTIFACT%[invalid_request%]"),
    "stale admission revision was not typed invalid_request")
local session_ok, session_error = pcall(artifacts.start_export, {
    expected_session_id = ("f"):rep(32), request_id = ("8"):rep(32),
    expected_revision = common.project_revision("project"),
    source = {kind = "render", render_id = project_guid},
}, {project_id = project_id})
check(not session_ok and tostring(session_error):match("^ARTIFACT%[unavailable%]"),
    "foreign admission session was not typed unavailable")
runtime.start_native_job = function()
    error("The REAPER bridge has too many running Lua jobs.", 0)
end
local queue_ok, queue_error = pcall(artifacts.start_export, {
    expected_session_id = session_id, request_id = ("9"):rep(32),
    expected_revision = common.project_revision("project"),
    source = {
        kind = "waveform", source = {take_guid = take_guid, origin = "take_accessor_seconds"},
        start_seconds = 0, frame_count = 48000, sample_rate_hz = 48000, channels = 1, bins = 8,
    },
}, {project_id = project_id})
check(not queue_ok and tostring(queue_error):match("^ARTIFACT%[quota%]"),
    "queue saturation was not typed quota")

local replay_calls = 0
local replay_revision = common.project_revision("project")
runtime.start_native_job = function()
    replay_calls = replay_calls + 1
    return admit_fixture_export()
end
local replay_args = {
    expected_session_id = session_id, request_id = ("c"):rep(32),
    expected_revision = replay_revision,
    source = {
        kind = "waveform", source = {take_guid = take_guid, origin = "take_accessor_seconds"},
        start_seconds = 0, frame_count = 48000, sample_rate_hz = 48000, channels = 1, bins = 8,
    },
}
local first_replay = artifacts.start_export(replay_args, {project_id = project_id})
local replay_job_id = first_replay.job_id
check(replay_job_id and replay_calls == 1, "initial replay job")
project_state_count = project_state_count + 1
local replayed = artifacts.start_export(replay_args, {project_id = project_id})
check(replayed.job_id == replay_job_id and replay_calls == 1,
    "matching request did not replay before the live revision check")
replay_args.deadline_seconds = 600.0
check(artifacts.start_export(replay_args, {project_id = project_id}).job_id == replay_job_id
    and replay_calls == 1, "an explicit default deadline did not match the canonical export")
replay_args.deadline_seconds = nil

-- Restarting with an unbound older key, without matching job/worker evidence,
-- must not turn it into a new reservation.
local launching_args = {
    expected_session_id = session_id, request_id = ("d"):rep(32),
    expected_revision = common.project_revision("project"),
    source = {
        kind = "waveform", source = {take_guid = take_guid, origin = "take_accessor_seconds"},
        start_seconds = 0, frame_count = 48000, sample_rate_hz = 48000, channels = 1, bins = 8,
    },
}
local request_dir = store.private_child(store.directory, "artifact-requests-v1")
mkdir(request_dir)
store.publish_control(request_dir, launching_args.request_id .. ".json", {
    version = 1, request_id = launching_args.request_id, instance_id = instance_id,
    session_id = session_id, project_id = project_id,
    canonical = artifacts._canonical_arguments(launching_args, true),
    state = "launching", created_unix_ms = (os.time() - 172800) * 1000,
})
local launching_calls = replay_calls
local launching_ok, launching_error = pcall(artifacts.start_export, launching_args,
    {project_id = project_id})
check(not launching_ok and tostring(launching_error):match("^ARTIFACT%[unavailable%]")
    and replay_calls == launching_calls,
    "launching reservation was replayed blindly")

-- Even an owner-side generation retirement is insufficient to identify and
-- confirm the termination of an otherwise unbound old launch.
local actual_generation = artifacts._generation()
check(store.generation_retired(actual_generation) == false,
    "unretired generation was reported retired by the real validator")
check(store.retire_generation("shutdown") == true, "real generation retirement proof failed")
check(store.generation_retired(actual_generation) == true,
    "real runtime validator did not accept its own retirement proof")
check(store.generation_retired({session_id = ("9"):rep(32), process_id = "other",
    process_start = "other", process_start_kind = "posix-ps-start"}) == false,
    "real runtime validator accepted a mismatched generation")
context.runtime.generation_retired = store.generation_retired
local real_id = ("3"):rep(32)
store.publish_control(request_dir, real_id .. ".json", {
    version = 1, request_id = real_id, instance_id = instance_id,
    session_id = session_id, project_id = project_id,
    canonical = "real-retired-generation", state = "launching",
    created_unix_ms = (os.time() - 86500) * 1000, generation = actual_generation,
})
runtime.start_native_job = function() replay_calls = replay_calls + 1; return admit_fixture_export() end
local before_retired_retry = replay_calls
local real_recovered = pcall(artifacts.start_export, {
    expected_session_id = session_id, request_id = real_id,
    expected_revision = common.project_revision("project"),
    source = {
        kind = "waveform", source = {take_guid = take_guid, origin = "take_accessor_seconds"},
        start_seconds = 0, frame_count = 48000, sample_rate_hz = 48000, channels = 1, bins = 8,
    },
}, {project_id = project_id})
check(not real_recovered and replay_calls == before_retired_retry,
    "generation retirement alone erased an unknown launch")
context.runtime.generation_retired = nil

-- Inject creation of the target key after lookup, just before the producer
-- attempts its exclusive publication. A racing corrupt entry takes precedence
-- over launching a new job.
local race_args = {
    expected_session_id = session_id, request_id = ("e"):rep(32),
    expected_revision = common.project_revision("project"),
    source = {
        kind = "waveform", source = {take_guid = take_guid, origin = "take_accessor_seconds"},
        start_seconds = 0, frame_count = 48000, sample_rate_hz = 48000, channels = 1, bins = 8,
    },
}
local race_path = request_dir .. "/" .. race_args.request_id .. ".json"
context.sync_private_file = function(path)
    if path:sub(1, #race_path) == race_path then write(race_path, "{racing corrupt key") end
    return true
end
runtime.start_native_job = function() fail("overwriting the racing key dispatched a job") end
local race_ok, race_failure = pcall(artifacts.start_export, race_args, {project_id = project_id})
context.sync_private_file = nil
check(not race_ok and tostring(race_failure):match("^ARTIFACT%[unavailable%]")
    and read(race_path) == "{racing corrupt key", "exclusive reservation overwrote uncertain evidence")

-- Error classification retains protocol worker codes and maps accessor and
-- slot failures to their domain codes.
local worker_code, worker_message = artifacts.classify("ARTIFACT[worker_lost]:gone")
check(worker_code == "worker_lost" and worker_message == "gone",
    "worker error code was not retained")
check(artifacts.classify("Audio accessor state changed during analysis.") == "source_changed",
    "accessor change was not source_changed")
check(artifacts.classify("The bridge already has two active artifact producers") == "quota",
    "producer slot exhaustion was not quota")

local function hex(bytes)
    return (bytes:gsub(".", function(byte) return string.format("%02x", byte:byte()) end))
end

-- Binary writer: zero-length finish and exact staged layout.
local zero = artifacts.begin_sink("project", {
    owner = owner, reserved_bytes = 0, expected_bytes = 0,
    format = {kind = "binary", media_type = "application/octet-stream"},
})
check(zero:finish().staged == true, "zero-length binary finish")
local zero_dir = store.artifact_directory(zero.artifact_id)
check(read(zero_dir .. "/payload") == "", "zero-length payload")
local staged = json.decode(read(zero_dir .. "/staged.json"))
check(staged.state == "staging" and staged.byte_count == 0 and staged.reserved_bytes == 0, "zero staged manifest")

-- Successive 65,536-byte blocks, NUL bytes, digest expectation and abort idempotence.
local binary = artifacts.begin_sink("project", {
    owner = owner, reserved_bytes = 131072, expected_bytes = 131072,
})
local block = string.rep("\0\255", 32768)
check(binary:append(block) == 65536, "first binary block")
check(binary:append(block) == 131072, "second binary block")
local descriptor = binary:finish(string.rep("a", 64))
check(descriptor.byte_count == 131072 and descriptor.sha256 == string.rep("a", 64), "binary descriptor")
check(read(store.artifact_directory(descriptor.artifact_id) .. "/payload") == block .. block, "binary payload")
local finished_abort_ok = pcall(function() binary:abort() end)
check(not finished_abort_ok, "finished writer accepted abort")

-- Overrun, short finish and invalid append bounds fail closed.
local bounded = artifacts.begin_sink("project", {owner = owner, reserved_bytes = 4, expected_bytes = 4})
local ok = pcall(function() bounded:append("abcde", 8) end)
check(not ok, "append over reservation was accepted")
ok = pcall(function() bounded:finish() end)
check(not ok, "short finish was accepted")
check(bounded:abort(), "abort after failed finish")
check(bounded:abort(), "abort is idempotent")
local maximum = artifacts.begin_sink("project", {owner = owner, reserved_bytes = 200000, expected_bytes = 200000})
ok = pcall(function() maximum:append(string.rep("x", 65537)) end)
check(not ok, "append above the binary block limit was accepted")
maximum:abort()

-- Job-local binary API: one writer, abort idempotence within the same job,
-- foreign handles rejected, and a finished writer cannot be aborted.
local job_record = {job_id = instance_id .. "-" .. ("8"):rep(32)}
local api = {}
local binary_job = {record = job_record}
artifacts.attach_job_api(api, "project", binary_job, {})
local id = api.artifact_begin(4)
check(binary_job.artifact_producer and binary_job.artifact_producer.version == 1
    and binary_job.artifact_producer.kind == "binary"
    and binary_job.artifact_producer.artifact_ids[1] == binary_job.artifact_writer.artifact_id,
    "binary producer marker missing")
check(api.artifact_append(id, "abcd") == 4, "binary job append")
check(api.artifact_abort(id), "first abort")
check(api.artifact_abort(id), "second abort in the same job")
local second = api.artifact_begin(2)
check(api.artifact_abort(second), "aborted writer frees the slot")
local finish_id = api.artifact_begin(0)
local finished = api.artifact_finish(finish_id)
check(finished.staged == true, "binary job finish")
check(read(store.artifact_directory(finished.artifact_id) .. "/staged.json") == nil,
    "binary staging became visible before job completion")
artifacts.finalize_job(binary_job, "completed")
check(read(store.artifact_directory(finished.artifact_id) .. "/staged.json") ~= nil,
    "completed binary job did not publish staged metadata")
check(not pcall(function() api.artifact_abort(finish_id) end), "finished writer aborted")
check(not pcall(function() api.artifact_append("writer1_" .. ("f"):rep(32), "x") end),
    "foreign writer handle accepted")
job_record.job_id = instance_id .. "-" .. ("9"):rep(32)
local other_api = {}
artifacts.attach_job_api(other_api, "project", {record = job_record}, {})
check(not pcall(function() other_api.artifact_append(id, "x") end), "foreign job writer accepted")

-- The runtime-owned registration API is used before payload bytes when present.
local registered_record = {job_id = instance_id .. "-" .. ("e"):rep(32)}
local registered_job = {record = registered_record}
local registered_api = {}
local registration
registered_api.register_artifact = function(artifact_id, kind)
    registration = {artifact_id = artifact_id, kind = kind}
    registered_record.artifact_producer = {
        version = 1, kind = kind, artifact_ids = json.array({artifact_id}),
    }
    return {version = 1, kind = kind, artifact_id = artifact_id, registered = true}
end
artifacts.attach_job_api(registered_api, "project", registered_job, registered_record)
local registered_id = registered_api.artifact_begin(1)
check(registration and registration.kind == "binary"
    and registered_record.artifact_producer.artifact_ids[1] == registration.artifact_id,
    "runtime artifact registration was not used")
registered_api.artifact_abort(registered_id)
check(registered_record.artifact_producer == nil,
    "aborted binary artifact identity was not removed from the job marker")

-- Fallback producer markers align with the public 16-ID boundary.
local marker_job = {record = {job_id = instance_id .. "-" .. ("c"):rep(32)}}
for index = 1, 16 do
    artifacts._producer_marker(marker_job, "binary",
        string.format("art1_%032x", index), nil)
end
local marker_limit_ok, marker_limit_error = pcall(artifacts._producer_marker,
    marker_job, "binary", string.format("art1_%032x", 17), nil)
check(not marker_limit_ok and tostring(marker_limit_error):find("sixteen", 1, true),
    "fallback producer marker accepted more than sixteen IDs")
local register_called = false
local register_limit_ok = pcall(artifacts._producer_marker, marker_job, "binary",
    string.format("art1_%032x", 18), function()
        register_called = true
        return {registered = true}
    end)
check(not register_limit_ok and not register_called,
    "runtime registration bypassed the sixteen-ID boundary")

-- Private mode is established before staging content is written.
do
    local writer = artifacts.begin_sink("project", {
        owner = owner, reserved_bytes = 0, expected_bytes = 0,
        format = {kind = "binary", media_type = "application/octet-stream"},
    })
    local original_fast, original_publish = store.fast_mode, store.publish_bytes
    local published = 0
    store.fast_mode = function() return true end
    store.publish_bytes = function(path, bytes, ...)
        local record = json.decode(bytes)
        check(record.durability == "file_synced" or record.durability == "atomic_unsynced",
            "native artifact publication used a durability marker the store rejects")
        published = published + 1
        return original_publish(path, bytes, ...)
    end
    writer:finish(nil, false)
    store.fast_mode, store.publish_bytes = original_fast, original_publish
    check(published == 2, "native artifact publication did not cover reservation and staging")
    writer:discard()
end

local function file_mode(path)
    -- GNU stat rejects BSD's -f format and still writes filesystem status to
    -- stdout, so inspect lines and accept only a numeric octal mode.
    for _, command in ipairs({
        "stat -c %a " .. quote(path) .. " 2>/dev/null",
        "stat -f %Lp " .. quote(path) .. " 2>/dev/null",
    }) do
        local pipe = io.popen(command, "r")
        if pipe then
            for line in pipe:lines() do
                local value = line:match("^%s*(%d+)%s*$")
                if value then
                    pipe:close()
                    return value
                end
            end
            pipe:close()
        end
    end
    return nil
end
if package.config:sub(1, 1) == "/" then
    local private_writer = artifacts.begin_sink("project", {
        owner = owner, reserved_bytes = 0, expected_bytes = 0,
        format = {kind = "binary", media_type = "application/octet-stream"},
    })
    local private_dir = store.artifact_directory(private_writer.artifact_id)
    check(file_mode(private_dir .. "/reservation.json") == "600",
        "durable reservation was not created with 0600")
    check(file_mode(private_dir .. "/payload.part") == "600",
        "payload staging was not created with 0600")
    local reservation = json.decode(read(private_dir .. "/reservation.json"))
    check(reservation.version == 1 and reservation.state == "reserving"
        and reservation.artifact_id == private_writer.artifact_id
        and reservation.owner.job_id == owner.job_id
        and reservation.job_id == owner.job_id
        and reservation.reserved_bytes == 0 and reservation.expected_bytes == 0
        and reservation.producer_kind == "binary"
        and reservation.format.kind == "binary"
        and reservation.durability == "atomic_unsynced", "durable reservation shape")
    private_writer:abort()
    check(file_mode(zero_dir .. "/staged.json") == "600", "staged manifest was not 0600")

    local format_writer = artifacts.begin_sink("project", {
        owner = owner, reserved_bytes = 0, expected_bytes = 0,
        format = {kind = "binary", media_type = "application/octet-stream"},
    })
    format_writer.format.metrics = json.array({{peak = 0, rms = 0, dc_offset = 0, clipped_samples = 0}})
    format_writer:finish(nil, true)
    local updated_reservation = json.decode(read(store.artifact_directory(format_writer.artifact_id)
        .. "/reservation.json"))
    check(updated_reservation.state == "staging"
        and updated_reservation.format.metrics[1].peak == 0,
        "reservation format was not finalized before staged publication")
    format_writer:discard()

    -- An injected trusted sync helper is used for both reservation and staged
    -- metadata; without one the record explicitly reports atomic_unsynced.
    local synced_paths = {}
    context.sync_private_file = function(path)
        synced_paths[#synced_paths + 1] = path
        return true
    end
    local synced_writer = artifacts.begin_sink("project", {
        owner = owner, reserved_bytes = 0, expected_bytes = 0,
        format = {kind = "binary", media_type = "application/octet-stream"},
    })
    synced_writer:finish(nil, false)
    local synced_staged = json.decode(read(store.artifact_directory(synced_writer.artifact_id)
        .. "/staged.json"))
    check(synced_staged.durability == "file_synced" and #synced_paths >= 3,
        "trusted private metadata sync helper was not applied")
    synced_writer:discard()
    context.sync_private_file = nil
end

-- Aborted writers leave no directory; retired tombstones are not counted.
local count_before, bytes_before = artifacts._usage()
for index = 1, 64 do
    local aborted_writer = artifacts.begin_sink("project", {
        owner = owner, reserved_bytes = 0, expected_bytes = 0,
        format = {kind = "binary", media_type = "application/octet-stream"},
    })
    local aborted_id = aborted_writer.artifact_id
    if index == 1 then
        local temp_dir = store.artifact_directory(aborted_id)
        local temp_file = assert(io.open(temp_dir .. "/reservation.json." .. ("a"):rep(32) .. ".tmp", "wb"))
        temp_file:write("partial")
        temp_file:close()
        local staged_temp = assert(io.open(temp_dir .. "/staged.json." .. ("b"):rep(32) .. ".tmp", "wb"))
        staged_temp:write("partial")
        staged_temp:close()
    end
    check(aborted_writer:abort(), "abort " .. index)
    check(not exists(store.artifact_directory(aborted_id)),
        "aborted artifact directory survived: " .. aborted_id)
end
-- Unknown children are pinned instead of being deleted by producer cleanup.
local pinned_writer = artifacts.begin_sink("project", {
    owner = owner, reserved_bytes = 0, expected_bytes = 0,
    format = {kind = "binary", media_type = "application/octet-stream"},
})
local pinned_dir = store.artifact_directory(pinned_writer.artifact_id)
local foreign = assert(io.open(pinned_dir .. "/foreign.bin", "wb"))
foreign:write("foreign")
foreign:close()
check(not pinned_writer:abort(), "producer abort claimed cleanup of a contested directory")
check(exists(pinned_dir .. "/foreign.bin"), "producer abort deleted an unknown file")
check(exists(pinned_dir .. "/reservation.json"), "producer abort removed contested reservation evidence")
assert(os.remove(pinned_dir .. "/foreign.bin"))
check(store.remove_artifact_directory(pinned_writer.artifact_id), "uncontested fixture cleanup failed")
local count_after, bytes_after = artifacts._usage()
check(count_after == count_before and bytes_after == bytes_before,
    "64 aborts changed private usage accounting")
for index = 1, 64 do
    local retired_id = string.format("art1_%032x", index + 4096)
    local directory = store.artifact_directory(retired_id)
    mkdir(directory)
    store.publish_control(directory, "record.json", {
        version = 1, state = "retired", artifact_id = retired_id, owner = owner,
        retired_unix_ms = os.time() * 1000, reason = "expired",
    })
end
local retired_count, retired_bytes = artifacts._usage()
check(retired_count == count_after and retired_bytes == bytes_after,
    "retired tombstones poisoned private usage accounting")
for index = 1, 64 do
    pcall(store.remove_artifact_directory, string.format("art1_%032x", index + 4096))
end

-- Deferred finished payloads are charged from their durable reservation until
-- commit/abort, and excess reservations fail typed quota.
local used_count, used_bytes = artifacts._usage()
local capacity = 1024 * 1024 * 1024
local each = math.min(256 * 1024 * 1024, math.floor((capacity - used_bytes) / 4) + 1)
local deferred = {}
local quota_seen = false
for _ = 1, 5 do
    local admitted, deferred_writer = pcall(artifacts.begin_sink, "project", {
        owner = owner, reserved_bytes = each, expected_bytes = 0,
        format = {kind = "binary", media_type = "application/octet-stream"},
    })
    if admitted then
        deferred_writer:finish(nil, true)
        deferred[#deferred + 1] = deferred_writer
    else
        check(tostring(deferred_writer):match("^ARTIFACT%[quota%]"),
            "deferred reservation exhaustion was not typed quota")
        quota_seen = true
        break
    end
end
check(quota_seen, "deferred reservations were not charged")
for _, deferred_writer in ipairs(deferred) do deferred_writer:discard() end
local final_count, final_bytes = artifacts._usage()
check(final_count == used_count and final_bytes == used_bytes,
    "deferred discard did not release durable reservation charge")

local function digest(path)
    local pipe = assert(io.popen("/usr/bin/perl -MDigest::SHA -e 'print Digest::SHA->new(256)->addfile($ARGV[0])->hexdigest' -- "
        .. quote(path)))
    local hash = pipe:read("*a")
    assert(pipe:close())
    return hash
end

-- Real render-copy helper and legacy certificate, with deterministic live
-- certificate mutation and cancellation at the cooperative boundary.
local source_path = root .. "/render.wav"
local render_bytes = "RIFF" .. string.rep("\1\2\3\4", 1024)
local source = assert(io.open(source_path, "wb")); source:write(render_bytes); source:close()
local render_digest = digest(source_path)
local fake_mcp = {
    artifact_job = {record = {job_id = instance_id .. "-" .. ("5"):rep(32)}},
    yield = function() shell("sleep 0.02") end,
    cancelled = function() return false, nil end,
}
local render_metadata = common.render_add_artifact("project", source_path, {
    bytes = #render_bytes, sha256 = render_digest, format = "WAVE", length_seconds = 10 / 48000,
    sample_rate = 48000, channels = 1, frame_count = 10,
})
local render_record = common.render_artifacts[render_metadata.artifact_id]
check(render_record and render_record.artifact_id == render_metadata.artifact_id,
    "actual render producer omitted artifact_id")
runtime.start_native_job = function(_, options)
    common.check_revision("project", options.expected_revision, true)
    return admit_fixture_export()
end
local render_export = artifacts.start_export({
    expected_session_id = session_id, request_id = ("a"):rep(32),
    expected_revision = common.project_revision("project"),
    source = {kind = "render", render_id = render_metadata.artifact_id},
}, {project_id = project_id})
check(render_export and render_export.job_id,
    "actual render producer record was not accepted for export")
local oversized = common.render_add_artifact("project", source_path, {
    bytes = 268435457, sha256 = render_digest, format = "WAVE", length_seconds = 1,
    sample_rate = 48000, channels = 1, frame_count = 48000,
})
local limit_ok, limit_error = pcall(artifacts.start_export, {
    expected_session_id = session_id, request_id = ("b"):rep(32),
    expected_revision = common.project_revision("project"),
    source = {kind = "render", render_id = oversized.artifact_id},
}, {project_id = project_id})
check(not limit_ok and tostring(limit_error):match("^ARTIFACT%[limit%]"),
    "oversized legacy render was not typed limit")
local render_descriptor = artifacts._run_export("project", {}, fake_mcp, "render", render_record,
    {kind = "rendered_audio", native_format = "WAVE", frame_count = 10, sample_rate_hz = 48000,
        channels = 1, source_render_id = render_metadata.artifact_id}, #render_bytes)
artifacts.finalize_job(fake_mcp.artifact_job, "completed")
check(render_descriptor.byte_count == #render_bytes and render_descriptor.sha256 == render_digest, "render descriptor")
check(fake_mcp.artifact_job.artifact_producer
    and fake_mcp.artifact_job.artifact_producer.version == 1
    and fake_mcp.artifact_job.artifact_producer.kind == "export"
    and fake_mcp.artifact_job.artifact_producer.artifact_ids[1] == render_descriptor.artifact_id,
    "export producer marker missing or wrong")
check(read(store.artifact_directory(render_descriptor.artifact_id) .. "/payload") == render_bytes, "render payload")

-- A same-size render mutation during the copy is rejected by the immutable
-- certificate comparison before the descriptor is published.
local large_path = root .. "/mutation.bin"
local large = assert(io.open(large_path, "wb"))
large:write(string.rep("m", 2 * 1024 * 1024))
large:close()
local mutation_meta = common.render_add_artifact("project", large_path, {
    bytes = 2 * 1024 * 1024, sha256 = digest(large_path), format = "WAVE",
    length_seconds = 1, sample_rate = 48000, channels = 1, frame_count = 48000,
})
local mutation_record = common.render_artifacts[mutation_meta.artifact_id]
local frozen_record = {}
for key, value in pairs(mutation_record) do frozen_record[key] = value end
fake_mcp.artifact_job.record.job_id = instance_id .. "-" .. ("a"):rep(32)
local mutation_yields = 0
fake_mcp.yield = function()
    mutation_yields = mutation_yields + 1
    if mutation_yields == 1 then mutation_record.format = "CHANGED" end
    shell("sleep 0.02")
end
fake_mcp.cancelled = function() return false, nil end
local mutation_ok, mutation_failure = pcall(function()
    artifacts._run_export("project", {}, fake_mcp, "render", frozen_record,
        {kind = "rendered_audio", native_format = "WAVE", frame_count = 48000,
            sample_rate_hz = 48000, channels = 1,
            source_render_id = mutation_meta.artifact_id}, 2 * 1024 * 1024)
end)
check(not mutation_ok and tostring(mutation_failure):match("^ARTIFACT%[source_changed%]"),
    "render mutation was not rejected as source_changed")

-- A cancelled render copy abort leaves no private staged payload.
local large_path = root .. "/large.bin"
local large = assert(io.open(large_path, "wb"))
large:write(string.rep("q", 2 * 1024 * 1024))
large:close()
fake_mcp.artifact_job.record.job_id = instance_id .. "-" .. ("7"):rep(32)
fake_mcp.yield = function() shell("sleep 0.02") end
fake_mcp.cancelled = function() return true, "cancelled" end
local cancel_ok, cancel_failure = pcall(function()
    artifacts._run_export("project", {}, fake_mcp, "render", {
        path = large_path, bytes = 2 * 1024 * 1024, sha256 = digest(large_path),
    }, {kind = "binary", media_type = "application/octet-stream"}, 2 * 1024 * 1024)
end)
check(not cancel_ok and tostring(cancel_failure):match("^ARTIFACT%[cancelled%]"),
    "cancelled render copy unexpectedly completed: " .. tostring(cancel_failure))

-- A maximally dense packed take at the exact limit must fit the normal
-- instruction budget on every validation/hash turn, including its terminal
-- record containing a NUL byte.
assert(loadfile(BRIDGE .. "/mcp_reaper_midi.lua"))(json, check, guid_pattern, function() return project_guid end, common)
local midi = common.midi_exports
local count = midi.max_export_bytes // 9
local tail = ("\0\255"):rep(4):sub(1, midi.max_export_bytes % 9)
local packed_limit = string.pack("<i4BI4", 0, 0, 0):rep(count - 1)
    .. string.pack("<i4BI4", 120, 0, #tail) .. tail
check(#packed_limit == 16777216, "packed export byte boundary moved")
local task = coroutine.create(function()
    return midi.export_format({raw = packed_limit, identity = "fixture", geometry = "timing", take_guid = take_guid},
        coroutine.yield)
end)
local turns, format = 0
while coroutine.status(task) ~= "dead" do
    debug.sethook(task, function() error("a packed MIDI turn exceeded the native job instruction limit", 0) end,
        "", 1000000)
    local success, result = coroutine.resume(task)
    debug.sethook(task)
    check(success, tostring(result))
    turns, format = turns + 1, result
end
check(turns > 700 and format.record_count == count, "packed MIDI validation/hash did not yield or lost records")

-- Analysis admission: exact rate/channel/frame arithmetic and the legacy
-- 65,536-scalar boundary vs immediately above it.
accessor_start, accessor_end = 0, 4
local creates_before = accessor_creates
local state_before = project_state_count
local prepared = analysis.prepare("project", {
    source = {take_guid = take_guid, origin = "take_accessor_seconds"},
    start_seconds = 0.25, frame_count = 48000, sample_rate_hz = 48000, channels = 1, bins = 128,
})
check(prepared.frame_count == 48000 and prepared.reserved_bytes == 48000 * 8 + 128 * 8, "analysis reservation")
check(prepared.format.kind == "waveform_minmax_f32le" and prepared.format.signal_stage == "pre_fx",
    "analysis format")
check(accessor_creates == creates_before and project_state_count == state_before,
    "job preparation created/destroyed an accessor and moved the revision")
check(prepared.revision == common.project_revision("project"), "prepared revision differs from live project")
check(prepared.format.revision == prepared.revision, "format revision differs from capture revision")
-- A genuine external change before/during capture remains rejected.
project_state_count = project_state_count + 1
check(not pcall(common.check_revision, "project", prepared.revision, true),
    "external change during capture was accepted")
local after_change = common.project_revision("project")
check(after_change ~= prepared.revision, "external change did not alter the revision")
check(not analysis._interval_fits(0, 4, 3.9, 48000, 48000),
    "analysis accepted an interval past the accessor")
check(analysis._interval_fits(0, 4, 2, 96000, 48000),
    "analysis rejected an exact accessor tail")
ok = pcall(function()
    analysis.prepare("project", {
        source = {take_guid = take_guid, origin = "take_accessor_seconds"},
        start_seconds = 0, frame_count = 16, sample_rate_hz = 48000, channels = 1, bins = 17,
    })
end)
check(not ok, "analysis accepted more bins than frames")

local function legacy_args(frames)
    return {take_guid = take_guid, sample_rate = 48000, channels = 1,
        start_seconds = 0, end_seconds = frames / 48000, bins = 8}
end
check(analysis.should_use_worker(legacy_args(65536), nil) == false, "65536 scalar boundary moved")
check(analysis.should_use_worker(legacy_args(65537), nil) == true, "65537 scalars did not enter the worker")
check(analysis._block_frames_for("legacy_inline", 1) == 4096, "legacy mono block size")
check(analysis._block_frames_for("legacy_inline", 2) == 4096, "legacy stereo block size")
check(analysis._block_frames_for("legacy_inline", 8) == 1024, "legacy eight-channel block size")
check(analysis._block_frames_for("artifact", 1) == 1024, "artifact mono block size")
check(analysis._block_frames_for("artifact", 8) == 512, "artifact eight-channel block size")

-- The legacy small path must survive threshold-probe accessor side effects
-- while still rejecting a genuinely stale caller revision.
accessor_start, accessor_end = 0, 2
local legacy_seen
context.workflow_handler = function()
    return function(project, options)
        check(project == "project", "legacy handler did not receive the project pointer")
        common.check_revision("project", options.expected_revision, true)
        legacy_seen = options.expected_revision
        return {legacy = true}
    end
end
local small_revision = common.project_revision("project")
local small = artifacts.start_audio_analysis({
    take_guid = take_guid, sample_rate = 48000, channels = 1,
    start_seconds = 0, end_seconds = 65536 / 48000, bins = 8,
    expected_revision = small_revision,
}, nil)
check(small.legacy == true and legacy_seen ~= small_revision,
    "legacy threshold probe did not refresh its internal revision")
check(not pcall(function()
    artifacts.start_audio_analysis({
        take_guid = take_guid, sample_rate = 48000, channels = 1,
        start_seconds = 0, end_seconds = 65536 / 48000, bins = 8,
        expected_revision = small_revision,
    }, nil)
end), "stale caller revision reached the legacy path")

-- Quota and owner-scoped directory validation.
check(not store.is_artifact_id("art1_short"), "short artifact ID accepted")
check(not store.is_artifact_id("art1_" .. ("z"):rep(32)), "non-hex artifact ID accepted")
check(store.is_artifact_id("art1_" .. ("a"):rep(32)), "valid artifact ID rejected")
ok = pcall(function() store.worker_directory("not-an-owned-job") end)
check(not ok, "foreign worker directory was accepted")

store.heartbeat(true)
os.execute("rm -rf -- " .. quote(root))
print("artifact Lua tests passed")
