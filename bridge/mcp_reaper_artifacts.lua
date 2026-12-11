-- Private artifact producers and job-local binary writers.
--
-- The immutable store and all range reads are owned by the Rust artifact store.
-- This module only writes a private staging payload plus a private staged
-- manifest. The store verifies the digest and publishes the ready record.
local json, check, common, context = ...
local artifacts = {}
local store, runtime = context.store, context.runtime
local separator = package.config:sub(1, 1)
local windows = separator == "\\"
local guid_pattern = "^{" .. ("%x"):rep(8) .. ("%-" .. ("%x"):rep(4)):rep(3)
    .. "%-" .. ("%x"):rep(12) .. "}$"
local max_payload = 256 * 1024 * 1024
local max_binary_block = 65536
local max_staging_artifacts = 64
local max_active_producers = 2
local max_instance_bytes = 1024 * 1024 * 1024
local max_control_bytes = 16 * 1024
local max_job_bytes = 2 * 1024 * 1024
local request_retention_ms = 24 * 60 * 60 * 1000
local render_copy_active = ".render-copy-active"
local active_sinks = 0
local live_render_sinks = {}
local export_requests = {}
local analysis

local function quote(path)
    return "'" .. path:gsub("'", "'\\''") .. "'"
end

local function random_hex_128()
    local bytes, failure
    if context.artifact_random_bytes then
        -- Test-only injection. Production context never sets this field.
        bytes = context.artifact_random_bytes()
        if type(bytes) ~= "string" or #bytes ~= 16 then
            failure = "The injected artifact entropy source did not return exactly 128 bits."
        end
    elseif windows and type(context.new_id) == "function" then
        -- The REAPER host GUID source is already used for bridge/session and
        -- job IDs. Keep artifact entropy off the blocking PowerShell path in
        -- steady fast-mode callbacks.
        local value = tostring(context.new_id()):lower():gsub("[^0-9a-f]", "")
        if #value >= 32 then return value:sub(1, 32) end
        failure = "The REAPER host returned insufficient artifact entropy."
    elseif windows then
        local pipe = store.windows.capture([[
$ErrorActionPreference = 'Stop'
$b = New-Object byte[] 16
$r = [Security.Cryptography.RandomNumberGenerator]::Create()
try { $r.GetBytes($b) } finally { $r.Dispose() }
[BitConverter]::ToString($b).Replace('-', '').ToLowerInvariant()
]])
        if not pipe then
            failure = "The Windows artifact entropy source is unavailable."
        else
            local value = pipe:read("*a") or ""
            local ok, _, code = pipe:close()
            value = value:gsub("%s+$", "")
            if ok ~= true and code ~= 0 then
                failure = "The Windows artifact entropy source failed."
            elseif #value ~= 32 or value:find("[^0-9a-f]") then
                failure = "The Windows artifact entropy source returned an invalid length."
            else
                return value
            end
        end
    else
        local file
        file, failure = io.open("/dev/urandom", "rb")
        if not file then
            failure = "The operating system artifact entropy source is unavailable."
        else
            bytes = file:read(16)
            local closed = file:close()
            if not closed then failure = "The artifact entropy source could not be closed." end
            if type(bytes) ~= "string" or #bytes ~= 16 then
                failure = "The operating system artifact entropy source returned fewer than 128 bits."
            end
        end
    end
    if failure or type(bytes) ~= "string" or #bytes ~= 16 then
        error("ARTIFACT[unavailable]:" .. (failure or
            "The operating system artifact entropy source returned an invalid length."), 0)
    end
    return (bytes:gsub(".", function(byte) return string.format("%02x", byte:byte()) end))
end

local function artifact_id()
    return "art1_" .. random_hex_128()
end

local function writer_id()
    -- Private writer handles are job-scoped and never public artifact IDs.
    return "writer1_" .. context.new_id()
end

local function item_guid(object)
    local ok, guid = reaper.GetSetMediaItemInfo_String(object, "GUID", "", false)
    return ok and guid or nil
end

local function midi_tools()
    if not common.midi_exports then
        local loaded = assert(loadfile(context.source_directory .. "mcp_reaper_midi.lua"))(
            json, check, guid_pattern, item_guid, common)
        check(type(loaded) == "function", "The MIDI producer module is unavailable.")
    end
    return common.midi_exports
end

local function analysis_tools()
    if not analysis then
        analysis = assert(loadfile(context.source_directory .. "mcp_reaper_analysis_worker.lua"))(
            json, check, common, context)
    end
    return analysis
end

local function raise(code, message)
    check(type(code) == "string" and type(message) == "string" and #message > 0 and #message <= 512,
        "Invalid artifact error.")
    error("ARTIFACT[" .. code .. "]:" .. message, 0)
end

artifacts.raise = raise

function artifacts.classify(problem)
    local message = tostring(problem)
    local code, text = message:match("^ARTIFACT%[([a-z_]+)%]:(.*)$")
    if code then return code, text end
    local lower = message:lower()
    if lower:find("revision", 1, true) or lower:find("accessor", 1, true)
        or lower:find("source changed", 1, true) or lower:find("size changed", 1, true)
        or lower:find("certificate changed", 1, true) or lower:find("midi source", 1, true) then
        return "source_changed", message
    end
    if lower:find("too many", 1, true) or lower:find("slot", 1, true)
        or lower:find("quota", 1, true) or lower:find("staging set is full", 1, true)
        or lower:find("active artifact producers", 1, true)
        or lower:find("job history is full", 1, true) then
        return "quota", message
    end
    if lower:find("nonfinite", 1, true) or lower:find("packed midi", 1, true)
        or lower:find("incomplete record", 1, true)
        or lower:find("digest", 1, true) or lower:find("hash", 1, true) then
        return "corrupt", message
    end
    if lower:find("deadline", 1, true) then return "deadline", message end
    if lower:find("cancel", 1, true) then return "cancelled", message end
    if lower:find("exceeds", 1, true) or lower:find("limit", 1, true)
        or lower:find("reservation", 1, true) then
        return "limit", message
    end
    if lower:find("worker", 1, true) and lower:find("unavailable", 1, true) then
        return "worker_unavailable", message
    end
    if lower:find("not found", 1, true) or lower:find("closed", 1, true)
        or lower:find("no longer open", 1, true) or lower:find("unavailable", 1, true) then
        return "unavailable", message
    end
    return "io", message
end

local function finite(value)
    return common.finite(value)
end

local function integer(value, minimum, maximum)
    return common.integer(value, minimum, maximum)
end

local function ensure_private_directory(path, owner)
    store.private_directory(path, owner)
end

local function exclusive_directory(path, owner)
    if windows then return store.exclusive_directory(path, owner) end
    local status = os.execute("umask 077; mkdir -- " .. quote(path) .. " 2>/dev/null")
    return status == true or status == 0
end

local function chmod_private(path)
    if windows then return true end
    local status = os.execute("chmod 600 " .. quote(path) .. " 2>/dev/null")
    return status == true or status == 0
end

local function create_private_file(path)
    if windows then
        if not store.create_private_file(path) then return nil, "Could not exclusively create a private artifact file." end
        local file = io.open(path, "r+b")
        if not file then return nil, "Could not create a private artifact file." end
        return file
    end
    local status = os.execute("umask 077; set -C; : > " .. quote(path))
    if not (status == true or status == 0) then
        return nil, "Could not exclusively create a private artifact file."
    end
    if not chmod_private(path) then
        os.remove(path)
        return nil, "Could not apply private artifact file permissions."
    end
    local file = io.open(path, "r+b")
    if not file then
        os.remove(path)
        return nil, "Could not open the private artifact file."
    end
    return file
end

local function sync_private_temp(path)
    local helper = context.sync_private_file
    if helper == nil then return "atomic_unsynced" end
    if type(helper) ~= "function" then return nil, "Invalid private metadata sync helper." end
    local ok, synced = pcall(helper, path)
    if not ok or synced ~= true then
        return nil, "The private metadata sync helper did not confirm the temp file."
    end
    return "file_synced"
end

local function temp_suffix()
    local value = tostring(context.new_id()):lower():gsub("[^0-9a-f]", "")
    if #value >= 32 then return value:sub(1, 32) end
    return random_hex_128()
end

local function replace_file(temporary, path)
    if type(store.replace_file) == "function" then return store.replace_file(temporary, path) end
    return os.rename(temporary, path)
end

local function write_private(path, content, exclusive, guard)
    if store.fast_mode and store.fast_mode() then
        if guard and not guard() then
            return false, "The private artifact record changed before publication."
        end
        local ok, failure = store.publish_bytes(path, content, max_control_bytes, true, nil,
            exclusive and "create_new" or "replace")
        if not ok then return false, failure or "Could not publish the private artifact record." end
        return true, "file_synced"
    end
    local temporary = path .. "." .. temp_suffix() .. ".tmp"
    local file, failure = create_private_file(temporary)
    if not file then return false, failure end
    local written = file:write(content)
    local closed = file:close()
    if not (written and closed) then
        os.remove(temporary)
        return false, "Could not write a private artifact record."
    end
    if not chmod_private(temporary) then
        os.remove(temporary)
        return false, "Could not retain private artifact record permissions."
    end
    local durability, sync_failure = sync_private_temp(temporary)
    if not durability then
        os.remove(temporary)
        return false, sync_failure
    end
    if guard and not guard() then
        os.remove(temporary)
        return false, "The private artifact record changed before publication."
    end
    local published
    if exclusive then
        if windows then
            -- Windows rename refuses an existing destination, so this is the
            -- exclusive publication primitive for a fresh private name.
            published = os.rename(temporary, path)
            if not published then os.remove(temporary) end
        else
            -- POSIX link creates exactly this destination name or fails. Unlike
            -- ln's directory behavior, it cannot place a file inside an existing
            -- directory at the key. An unreadable key still owns its name.
            published = os.execute("/usr/bin/perl -e 'exit(link($ARGV[0], $ARGV[1]) ? 0 : 1)' -- "
                .. quote(temporary) .. " " .. quote(path))
            os.remove(temporary)
        end
    else
        published = replace_file(temporary, path)
    end
    if not published then
        os.remove(temporary)
        return false, "Could not atomically publish a private artifact record."
    end
    return true, durability
end

local function write_private_json(path, value, exclusive, guard)
    if type(value) == "table" and value.durability == nil then
        value.durability = ((store.fast_mode and store.fast_mode()) or context.sync_private_file)
            and "file_synced" or "atomic_unsynced"
    end
    local encoded = json.encode(value)
    if #encoded > max_control_bytes then return false, "The private artifact record exceeds 16 KiB." end
    return write_private(path, encoded, exclusive, guard)
end

-- Count reserved bytes by reading only private staged and ready metadata.
-- This is an admission estimate; the Rust store remains the quota authority.
local function usage()
    local count, bytes, remaining_copies = 0, 0, 0
    if not store.is_artifact_id then return count, bytes, remaining_copies end
    reaper.EnumerateSubdirectories(store.artifacts_directory, -1)
    local index = 0
    while true do
        local name = reaper.EnumerateSubdirectories(store.artifacts_directory, index)
        if not name then break end
        index = index + 1
        if store.is_artifact_id(name) then
            local directory = store.private_child(store.artifacts_directory, name)
            local record = store.read_control(directory, "record.json")
            local state = record and record.state
            if state == "ready" then
                local charged = record.artifact and tonumber(record.artifact.byte_count)
                if charged and charged >= 0 then
                    count, bytes = count + 1, bytes + charged
                end
            elseif state ~= "retired" then
                -- Count one artifact for a live reservation or staged payload;
                -- never add both records together while transitioning.
                local reservation = store.read_control(directory, "reservation.json")
                local staged = store.read_control(directory, "staged.json")
                local reserved = tonumber(reservation and reservation.reserved_bytes)
                    or tonumber(staged and staged.reserved_bytes)
                if reserved and reserved >= 0 then
                    count, bytes = count + 1, bytes + reserved
                end
                if reservation and reservation.producer_kind == "render_copy" and not live_render_sinks[name] then
                    local _, state = store.read_private_record(
                        store.private_child(directory, render_copy_active), max_control_bytes)
                    if state ~= "absent" then remaining_copies = remaining_copies + 1 end
                end
            end
        end
    end
    return count, bytes, remaining_copies
end

local function request_directory()
    local path = store.private_child(store.directory, "artifact-requests-v1")
    local ok, failure = pcall(store.private_directory, path)
    if not ok then raise("io", tostring(failure)) end
    return path
end

local function generation()
    local manifest = store.manifest and store.manifest(context.instance_id)
    if manifest and manifest.session_id ~= context.session_id then return nil end
    return {
        session_id = context.session_id,
        process_id = manifest and manifest.process_id or nil,
        process_start = manifest and manifest.process_start or nil,
        process_start_kind = manifest and manifest.process_start_kind or nil,
    }
end

local function canonical_arguments(args, legacy)
    local source = args.source or {}
    local kind = type(source.kind) == "string" and source.kind or ""
    local function number_field(value)
        if not legacy and finite(value) then return json.encode(value == 0 and 0 or value) end
        return tostring(value)
    end
    local fields = {"kind=" .. kind,
        "revision=" .. (legacy and args.expected_revision or json.quote(args.expected_revision)),
        "deadline=" .. (legacy and tostring(args.deadline_seconds) or number_field(args.deadline_seconds or 600))}
    if kind == "render" then
        fields[#fields + 1] = "render=" .. tostring(source.render_id):upper()
    elseif kind == "midi" then
        fields[#fields + 1] = "take=" .. tostring(source.take_guid):upper()
    elseif kind == "waveform" then
        local origin = source.source or {}
        fields[#fields + 1] = "track=" .. tostring(origin.track_guid or ""):upper()
        fields[#fields + 1] = "take=" .. tostring(origin.take_guid or ""):upper()
        fields[#fields + 1] = "origin=" .. tostring(origin.origin)
        for _, key in ipairs({"start_seconds", "frame_count", "sample_rate_hz", "channels", "bins"}) do
            fields[#fields + 1] = key .. "=" .. number_field(source[key])
        end
    else
        fields[#fields + 1] = "source=" .. json.encode(source)
    end
    return table.concat(fields, "\n")
end

local function is_id(value)
    return type(value) == "string" and #value == 32 and not value:find("[^0-9a-f]")
end

local function valid_job_id(value)
    return type(value) == "string" and #value == 65
        and value:sub(1, 33) == context.instance_id .. "-" and is_id(value:sub(34))
end

local proven_terminal = {completed = true, failed = true, cancelled = true, expired = true}
local unsettled_job = {queued = true, running = true, cancelling = true, unreachable = true, lost = true}

local function valid_request(record, id, now)
    if record.version ~= 1 or record.request_id ~= id
        or record.instance_id ~= context.instance_id or not is_id(record.session_id)
        or not is_id(record.project_id) or type(record.canonical) ~= "string"
        or not integer(record.created_unix_ms, 1, now) then
        return false
    end
    if record.launch_id ~= nil then
        return is_id(record.launch_id)
            and ((record.state == "launching" and record.job_id == nil)
                or (record.state == "job" and valid_job_id(record.job_id)))
            and store.is_artifact_id(record.artifact_id)
            and (record.source_kind == "midi" or record.source_kind == "render" or record.source_kind == "waveform")
            and ((record.terminal_unix_ms == nil and record.terminal_state == nil)
                or (record.state == "job" and integer(record.terminal_unix_ms, record.created_unix_ms, now)
                    and proven_terminal[record.terminal_state]))
    end
    -- Older keys may be missing a job or the launch linkage. Keep them pinned
    -- when we cannot corroborate the old job; never treat them as new.
    return record.artifact_id == nil and record.source_kind == nil and record.terminal_unix_ms == nil
        and (record.state ~= "job" or valid_job_id(record.job_id))
end

local function request_link(request)
    return {version = 1, job_id = request.job_id, request_id = request.request_id, launch_id = request.launch_id,
        canonical = request.canonical, source_kind = request.source_kind, artifact_id = request.artifact_id}
end

local function matches_request_job(request, job)
    if not job or job.job_id ~= request.job_id or job.instance_id ~= request.instance_id
        or job.session_id ~= request.session_id or job.project_id ~= request.project_id
        or job.wire_version ~= 1 or type(job.log) ~= "string" or type(job.log_truncated) ~= "boolean"
        or not (proven_terminal[job.state] or unsettled_job[job.state])
        or not integer(job.created_unix_ms, request.created_unix_ms, os.time() * 1000) then
        return false
    end
    local marker = job.artifact_producer
    if not (json.is_object(marker) and marker.version == 1 and marker.kind == "export"
        and json.is_array(marker.artifact_ids) and #marker.artifact_ids == 1
        and store.is_artifact_id(marker.artifact_ids[1])) then
        return false
    end
    local link = job.artifact_export_request
    if request.launch_id == nil then return link == nil end
    if marker.artifact_ids[1] ~= request.artifact_id then return false end
    -- The current runtime registers the unpredictable artifact ID with the
    -- queued job before dispatch. The first job turn also persists the
    -- request/canonical linkage. A running or terminal job must carry it.
    if link == nil then
        return (job.state == "queued" or job.state == "cancelling") and job.persistence_phase == "artifact_registered"
    end
    return json.is_object(link) and link.version == 1 and link.request_id == request.request_id
        and link.launch_id == request.launch_id and link.canonical == request.canonical
        and link.source_kind == request.source_kind and link.artifact_id == request.artifact_id
        and link.job_id == request.job_id
end

local function job_termination(request, job, now)
    if not matches_request_job(request, job) or not proven_terminal[job.state]
        or job.persistence_phase ~= "terminal" or job.recovery_write_failed
        or (type(job.artifact_error) == "table" and job.artifact_error.code == "worker_lost")
        or not integer(job.created_unix_ms, request.created_unix_ms, now)
        or not integer(job.updated_unix_ms, job.created_unix_ms, now)
        or not store.job_artifact_evidence(job).settled then
        return nil
    end
    return job.updated_unix_ms
end

local function same_request(filename, previous)
    local current
    if windows then
        -- This guard runs in the producer coroutine while the same process owns
        -- the private request. A plain bounded read avoids a synchronous helper
        -- process at the publication boundary.
        local file = io.open(filename, "rb")
        if file then
            local data = file:read(max_control_bytes + 1)
            file:close()
            if data and #data <= max_control_bytes then
                local ok, value = pcall(json.decode, data)
                if ok and json.is_object(value) then current = value end
            end
        end
    else
        current = store.read_private_record(filename, max_control_bytes)
    end
    if not current then return false end
    for _, field in ipairs({"version", "request_id", "instance_id", "session_id", "project_id", "canonical",
        "state", "created_unix_ms", "launch_id", "job_id", "artifact_id", "source_kind",
        "terminal_unix_ms", "terminal_state"}) do
        if current[field] ~= previous[field] then return false end
    end
    return true
end

local function expected_producer(request)
    return {version = 1, kind = "export", artifact_ids = json.array({request.artifact_id})}
end

local function read_request_job(request)
    if not valid_job_id(request.job_id) then return nil, "unreadable" end
    local directory = store.private_child(store.directory, "jobs")
    return store.read_private_record(store.private_child(directory, request.job_id .. ".json"), max_job_bytes)
end

local function replay_request(filename, args, project, canonical)
    local request, visibility = store.read_private_record(filename, max_control_bytes)
    if visibility == "absent" then return nil end
    local now = os.time() * 1000
    if not request or not valid_request(request, args.request_id, now) then
        raise("unavailable", "The existing export request key cannot be verified; it was retained.")
    end
    local job, job_visibility = read_request_job(request)
    local termination = job_termination(request, job, now)
    if request.terminal_unix_ms then
        if termination then
            termination = math.max(termination, request.terminal_unix_ms)
        elseif job_visibility == "absent" then
            request.artifact_producer = expected_producer(request)
            if store.job_artifact_evidence(request).settled then termination = request.terminal_unix_ms end
        end
    end
    -- The Lua journal clock is rounded down to seconds. Wait through that
    -- last second to retain a full 24 hours after the observed termination.
    if termination and now - termination > request_retention_ms then
        if not same_request(filename, request) or not os.remove(filename) then
            raise("io", "The settled export request key could not be retired.")
        end
        return nil
    end
    if request.session_id ~= context.session_id then
        raise("unavailable", "The request ID belongs to another bridge session.")
    end
    if request.launch_id == nil then canonical = canonical_arguments(args, true) end
    if request.project_id ~= project.id or request.canonical ~= canonical then
        raise("invalid_request", "The request ID was already used for different artifact arguments.")
    end
    if request.state == "job" and matches_request_job(request, job) then
        return job
    end
    raise("unavailable", "The previous export launch could not be reconciled with its owning producer job.")
end

local function preserve_export_termination(job, request, state, pending)
    -- The finalizer runs after the producer coroutine has stopped. A terminal
    -- proof survives ordinary history pruning without treating inferred loss
    -- or an unconfirmed external writer as a stopped producer.
    if pending or not proven_terminal[state] or not matches_request_job(request, job)
        or (type(job.artifact_error) == "table" and job.artifact_error.code == "worker_lost") then
        return
    end
    local directory = store.private_child(store.directory, "artifact-requests-v1")
    local filename = store.private_child(directory, request.request_id .. ".json")
    local now = os.time() * 1000
    if not integer(job.created_unix_ms, request.created_unix_ms, now) then return end
    local ended = {}
    for field, value in pairs(request) do ended[field] = value end
    ended.terminal_unix_ms, ended.terminal_state = now, state
    return write_private_json(filename, ended, false, function() return same_request(filename, request) end)
end

local Writer = {}
Writer.__index = Writer

local function remove_own_staging(directory, id, owner)
    if windows then return store.remove_artifact_staging(id, owner) end
    -- Preflight the complete staging directory. A ready record, active copy,
    -- foreign entry, special file or link retains all the producer evidence.
    local state, entries = store.scoped_inventory(directory, 32)
    if state ~= "readable" then return state == "absent" end
    for name, metadata in pairs(entries) do
        local control, suffix = name:match("^([a-z%-]+%.json)%.([0-9a-f]+)%.tmp$")
        local allowed = name == "payload.part" or name == "payload" or name == "reservation.json"
            or name == "staged.json" or ((control == "reservation.json" or control == "staged.json") and is_id(suffix))
        if metadata.kind ~= "file" or not allowed then return false end
    end
    local owned
    for _, name in ipairs({"reservation.json", "staged.json"}) do
        if entries[name] then
            local record = store.read_private_record(store.private_child(directory, name), max_control_bytes, entries[name])
            local recorded = record and record.owner
            if not (recorded and record.artifact_id == id and recorded.job_id == owner.job_id
                and recorded.instance_id == owner.instance_id and recorded.session_id == owner.session_id
                and recorded.project_id == owner.project_id) then return false end
            owned = true
        end
    end
    if not owned and next(entries) then return false end
    local latest_state, latest_entries = store.scoped_inventory(directory, 32)
    if latest_state ~= "readable" then return false end
    for name, metadata in pairs(latest_entries) do
        if not entries[name] or entries[name].identity ~= metadata.identity then return false end
    end
    for name in pairs(entries) do
        if not latest_entries[name] then return false end
    end
    for name in pairs(entries) do
        if name ~= "reservation.json" and name ~= "staged.json"
            and not os.remove(store.private_child(directory, name)) then
            return false
        end
    end
    for _, name in ipairs({"staged.json", "reservation.json"}) do
        if entries[name] and not os.remove(store.private_child(directory, name)) then return false end
    end
    return os.remove(directory) == true
end

local function close_writer(writer)
    if writer.file then
        local closed = writer.file:close()
        writer.file = nil
        check(closed, "Could not close the private artifact staging file.")
    elseif writer.stream and not writer.stream.closed then
        writer.stream:close()
    end
end

function Writer:append(bytes, maximum)
    if self.state ~= "staging" then
        raise("invalid_request", "The artifact writer is already finished or aborted.")
    end
    if not (type(bytes) == "string" and #bytes > 0 and #bytes <= (maximum or max_binary_block)) then
        raise("limit", "Artifact append blocks must contain 1 to "
            .. (maximum or max_binary_block) .. " bytes.")
    end
    if self.total + #bytes > self.reserved_bytes then
        raise("limit", "The artifact producer exceeded its reservation.")
    end
    if self.stream then
        local written, failure = self.stream:write(bytes)
        if not written then raise("io", failure or "Could not write the private artifact staging block.") end
        self.total = written
        return self.total
    end
    if not self.file:write(bytes) then raise("io", "Could not write the private artifact staging block.") end
    self.total = self.total + #bytes
    return self.total
end

function Writer:abort()
    if self.state == "aborted" then return self.cleanup_settled end
    if self.state ~= "staging" then raise("invalid_request", "A finished artifact writer cannot be aborted.") end
    self.state = "aborted"
    if self.stream and not self.stream.finished then pcall(self.stream.abort, self.stream) end
    close_writer(self)
    self.cleanup_settled = not self.copy_pending and remove_own_staging(self.directory, self.artifact_id, self.owner)
    if self.on_close then self.on_close() end
    return self.cleanup_settled
end

function Writer:discard()
    if self.state == "aborted" then return self.cleanup_settled end
    if self.state == "staging" then return self:abort() end
    if self.state ~= "finished" then return true end
    self.state = "aborted"
    -- A committed ready/retired record is authoritative. Never delete it from
    -- a late job failure; only clean our unpublished staging names.
    self.cleanup_settled = remove_own_staging(self.directory, self.artifact_id, self.owner)
    return self.cleanup_settled
end

function Writer:publish_staged()
    if not self.deferred or not self.staged_record then return true end
    local ok, failure = write_private_json(self.directory .. separator .. "staged.json", self.staged_record)
    check(ok, failure or "Could not publish the private staged artifact manifest.")
    os.remove(self.directory .. separator .. "reservation.json")
    self.deferred, self.staged_record = false, nil
    return true
end

function Writer:finish(expect_sha256, defer_publish)
    if self.state ~= "staging" then
        raise("invalid_request", "The artifact writer is already finished or aborted.")
    end
    if self.total ~= self.expected_bytes then
        raise("limit", "The artifact producer did not write its reserved byte count.")
    end
    check(expect_sha256 == nil or (type(expect_sha256) == "string" and #expect_sha256 == 64
        and not expect_sha256:find("[^0-9a-f]")), "Invalid artifact SHA-256.")
    close_writer(self)
    if self.stream then
        local sealed, failure = self.stream:seal(self.total)
        check(sealed, failure or "Could not durably publish the private artifact payload.")
    else
        local published
        if windows then published = os.rename(self.part_path, self.payload_path)
        else published = replace_file(self.part_path, self.payload_path) end
        check(published, "Could not publish the private artifact payload.")
    end
    self.reservation_record.format = self.format
    self.reservation_record.state = "staging"
    local reserved_ok, reserved_failure = write_private_json(
        self.directory .. separator .. "reservation.json", self.reservation_record)
    if not reserved_ok then
        raise("io", reserved_failure or "Could not finalize the durable artifact reservation.")
    end
    local now = os.time() * 1000
    local staged = {
        version = 1,
        state = "staging",
        artifact_id = self.artifact_id,
        owner = self.owner,
        created_unix_ms = now,
        reserved_bytes = self.reserved_bytes,
        byte_count = self.total,
        format = self.format,
        expected_sha256 = expect_sha256 or self.expected_sha256,
        source_sha256 = self.source_sha256,
        source_path = self.source_path,
    }
    if defer_publish then
        self.staged_record, self.deferred = staged, true
    else
        local ok, failure = write_private_json(self.directory .. separator .. "staged.json", staged)
        check(ok, failure or "Could not publish the private staged artifact manifest.")
        os.remove(self.directory .. separator .. "reservation.json")
    end
    self.state = "finished"
    if self.on_close then self.on_close() end
    local descriptor = {
        staged = true,
        version = 1,
        artifact_id = self.artifact_id,
        owner = self.owner,
        created_unix_ms = now,
        byte_count = self.total,
        sha256 = staged.expected_sha256,
        format = self.format,
    }
    if descriptor.sha256 == nil then descriptor.sha256 = json.null end
    self.descriptor = descriptor
    return descriptor
end

function artifacts.begin_sink(project, options)
    check(json.is_object(options), "Invalid artifact sink options.")
    check(type(options.owner) == "table" and json.is_object(options.owner), "Invalid artifact owner.")
    local reserved = options.reserved_bytes
    local expected = options.expected_bytes == nil and reserved or options.expected_bytes
    if not integer(reserved, 0, max_payload) then
        raise("limit", "The artifact reservation must be from 0 to 268435456 bytes.")
    end
    if not integer(expected, 0, max_payload) then
        raise("limit", "The artifact payload must be from 0 to 268435456 bytes.")
    end
    if expected > reserved then raise("limit", "An artifact payload cannot exceed its reservation.") end
    check(options.format == nil or json.is_object(options.format), "Invalid artifact format metadata.")
    local count, bytes, remaining_copies = usage()
    if count >= max_staging_artifacts then raise("quota", "The private artifact staging set is full.") end
    if bytes + reserved > max_instance_bytes then
        raise("quota", "The private artifact store quota is exhausted.")
    end
    if active_sinks + remaining_copies >= max_active_producers then
        raise("quota", "The bridge already has two active artifact producers.")
    end
    if not windows then ensure_private_directory(store.artifacts_directory) end

    local id = options.artifact_id
    local directory
    if id ~= nil then
        check(store.is_artifact_id(id), "Invalid reserved artifact ID.")
        directory = store.artifact_directory(id)
        if not exclusive_directory(directory, options.owner) then
            -- The reserved ID is already bound to this producer. A retry may
            -- observe the directory created by an earlier failed publication
            -- attempt; validate it privately instead of treating it as a
            -- foreign reservation.
            if store.fast_mode and store.fast_mode() then
                -- A previous helper may have died with an unpublished
                -- payload.part. The native probe only removes exact owned
                -- staging evidence, never a record or foreign entry.
                store.remove_artifact_staging(id, options.owner)
                check(exclusive_directory(directory, options.owner),
                    "The reserved artifact staging directory already exists.")
            else
                local ok = pcall(store.private_directory, directory, options.owner)
                check(ok, "The reserved artifact staging directory already exists.")
            end
        end
    else
        for _ = 1, 8 do
            id = artifact_id()
            directory = store.artifact_directory(id)
            if exclusive_directory(directory, options.owner) then break end
            id = nil
        end
        check(id, "Could not allocate a unique private artifact staging directory.")
    end
    local reservation = {
        version = 1,
        state = "reserving",
        artifact_id = id,
        owner = options.owner,
        job_id = options.owner.job_id,
        created_unix_ms = os.time() * 1000,
        reserved_bytes = reserved,
        expected_bytes = expected,
        producer_kind = options.producer_kind or "binary",
        format = options.format or {kind = "binary", media_type = "application/octet-stream"},
    }
    if not write_private_json(directory .. separator .. "reservation.json", reservation) then
        remove_own_staging(directory, id, options.owner)
        raise("io", "Could not publish the durable private artifact reservation.")
    end
    local part = store.private_child(directory, "payload.part")
    local file, stream
    if not windows or options.producer_kind ~= "render_copy" then
        local failure
        if store.fast_mode and store.fast_mode() then
            stream, failure = store.open_private_stream(part, options.owner, {mode = "create_new"})
            if not stream then
                remove_own_staging(directory, id, options.owner)
                raise("io", failure or "Could not create the private artifact staging stream.")
            end
        else
            file, failure = create_private_file(part)
            if not file then
                remove_own_staging(directory, id, options.owner)
                raise("io", failure or "Could not create the private artifact staging file.")
            end
        end
    end
    active_sinks = active_sinks + 1
    if options.producer_kind == "render_copy" then live_render_sinks[id] = true end
    local writer
    writer = setmetatable({
        artifact_id = id, directory = directory, part_path = part,
        payload_path = store.private_child(directory, "payload"),
        file = file, stream = stream, total = 0, reserved_bytes = reserved, expected_bytes = expected,
        owner = options.owner, format = options.format or {kind = "binary", media_type = "application/octet-stream"},
        expected_sha256 = options.expected_sha256, source_sha256 = options.source_sha256,
        source_path = options.source_path, state = "staging",
        reservation_record = reservation,
        on_close = function()
            if active_sinks > 0 then active_sinks = active_sinks - 1 end
            live_render_sinks[id] = nil
            writer.on_close = nil
        end,
    }, Writer)
    return writer
end

-- The same fixed POSIX interpreter used by the private spool metadata reader.
-- Its process-local cwd is set from each checked directory handle so a path
-- replacement can never redirect a later component lookup. REAPER does no
-- source open, read or hash work, and the helper never opens the source twice.
local render_copy_helper = [=[
use strict;
use Fcntl qw(:DEFAULT :mode);
use Digest::SHA;

my ($stage_path, $source_path, $size, $digest, $token, $result_temp, $seconds) = @ARGV;
my $safe = O_NOFOLLOW | O_NONBLOCK;
sub same_inode { join(':', @{$_[0]}[0,1,2]) eq join(':', @{$_[1]}[0,1,2]) }
sub stamp { join ':', @{$_[0]}[0,1,2,3,7,9,10] }
sub private_file { S_ISREG($_[0]->[2]) && $_[0]->[3] == 1 && $_[0]->[4] == $> && !($_[0]->[2] & 0077) }
sub enter { chdir $_[0] or die "$_[1]\n" }

sub walk_to_parent {
    my ($path, $error) = @_;
    my @parts = split '/', $path, -1;
    die "$error\n" unless @parts > 1 && shift(@parts) eq '';
    die "$error\n" if grep { $_ eq '' || $_ eq '.' || $_ eq '..' } @parts;
    my $name = pop @parts;
    sysopen my $directory, '/', O_RDONLY | O_DIRECTORY | $safe or die "$error\n";
    my @chain;
    for my $part (@parts) {
        enter($directory, $error);
        my @entry = lstat $part;
        die "$error\n" unless @entry && S_ISDIR($entry[2]);
        sysopen my $child, $part, O_RDONLY | O_DIRECTORY | $safe or die "$error\n";
        die "$error\n" unless same_inode(\@entry, [stat $child]);
        push @chain, [$directory, $part, \@entry];
        $directory = $child;
    }
    return ($directory, $name, \@chain);
}

$SIG{ALRM} = sub { die "deadline\n" };
alarm $seconds;
my ($parent, $stage_name) = walk_to_parent($stage_path, 'io');
enter($parent, 'io');
my @stage_entry = lstat $stage_name;
die "io\n" unless @stage_entry && S_ISDIR($stage_entry[2]) && $stage_entry[4] == $>
    && !($stage_entry[2] & 0077);
sysopen my $stage, $stage_name, O_RDONLY | O_DIRECTORY | $safe or die "io\n";
die "io\n" unless same_inode(\@stage_entry, [stat $stage]);
enter($stage, 'io');
my @active = lstat '.render-copy-active';
die "io\n" unless @active && private_file(\@active);

my $result = eval {
    my @part = lstat 'payload.part';
    die "io\n" unless @part && private_file(\@part) && $part[7] == 0;
    sysopen my $output, 'payload.part', O_WRONLY | $safe or die "io\n";
    die "io\n" unless stamp(\@part) eq stamp([stat $output]);

    my ($directory, $file, $chain) = walk_to_parent($source_path, 'path_denied');
    enter($directory, 'path_denied');
    my @source = lstat $file;
    die "path_denied\n" unless @source && S_ISREG($source[2]);
    sysopen my $input, $file, O_RDONLY | $safe or die "path_denied\n";
    die "source_changed\n" unless $source[7] == $size && stamp(\@source) eq stamp([stat $input]);

    enter($stage, 'io');
    my $sha = Digest::SHA->new(256);
    my $remaining = $size;
    while ($remaining) {
        die "cancelled\n" if lstat "reservation.json.$token.tmp";
        my $length = $remaining > 65536 ? 65536 : $remaining;
        my $count = sysread($input, my $bytes, $length);
        die "source_changed\n" unless defined($count) && $count > 0;
        $sha->add($bytes);
        my $offset = 0;
        while ($offset < $count) {
            my $written = syswrite($output, $bytes, $count - $offset, $offset);
            die "io\n" unless defined($written) && $written > 0;
            $offset += $written;
        }
        $remaining -= $count;
    }
    my $extra = sysread($input, my $tail, 1);
    die "source_changed\n" unless defined($extra) && !$extra && $sha->hexdigest eq $digest;
    for my $edge (@$chain) {
        enter($edge->[0], 'source_changed');
        die "source_changed\n" unless same_inode($edge->[2], [lstat $edge->[1]]);
    }
    enter($directory, 'source_changed');
    die "source_changed\n" unless stamp(\@source) eq stamp([lstat $file])
        && stamp(\@source) eq stamp([stat $input]);
    close $input or die "io\n";
    enter($stage, 'io');
    my @end = stat $output;
    die "io\n" unless @end && $end[7] == $size && private_file(\@end)
        && stamp(\@end) eq stamp([lstat 'payload.part']);
    close $output or die "io\n";
    'copied';
};
my $problem = $@;
alarm 0;
$result = $problem =~ /\A(path_denied|source_changed|cancelled|deadline)\n\z/ ? $1 : 'io'
    unless defined $result;

# The result is published only after closing the staging handle. The active
# entry pins recovery until the helper has stopped all payload writes.
enter($stage, 'io');
sysopen my $status, $result_temp, O_WRONLY | O_CREAT | O_EXCL | $safe, 0600 or die "io\n";
print {$status} qq({"version":1,"token":"$token","result":"$result"}) or die "io\n";
close $status or die "io\n";
rename $result_temp, "staged.json.$token.tmp" or die "io\n";
die "io\n" unless same_inode(\@active, [lstat '.render-copy-active']);
unlink '.render-copy-active' or die "io\n";
]=]

local copy_errors = {
    path_denied = "The certified render path is absent, linked or not a regular file.",
    source_changed = "The render source identity, size or digest changed after certification.",
    cancelled = "The render artifact copy was cancelled.",
    deadline = "The render artifact copy deadline elapsed.",
    io = "The private render copy could not be staged.",
}

local function copy_render(writer, prepared, mcp)
    close_writer(writer)
    local token = random_hex_128()
    local active = store.private_child(writer.directory, render_copy_active)
    -- Both controls are unpublished staging evidence, using the store's
    -- existing confined staging-temp convention.
    local result_path = store.private_child(writer.directory, "staged.json." .. token .. ".tmp")
    local cancel_path = store.private_child(writer.directory, "reservation.json." .. token .. ".tmp")
    local result_temp = "staged.json." .. temp_suffix() .. ".tmp"
    local now = reaper.time_precise()
    local deadline = mcp.artifact_job.deadline
    local lifetime = math.min(600, math.max(1, math.ceil(deadline and deadline - now or 600)))
    local command, script_path
    if windows then
        local win = store.windows
        local module = assert(debug.getinfo(1, "S").source:match("^@(.*[/\\])"))
        local body = dofile(module .. "mcp_reaper_windows_render_copy.lua")
        local script = "$ErrorActionPreference='Stop'\n$StagePath=" .. win.literal(writer.directory)
            .. "\n$SourcePath=" .. win.literal(prepared.path) .. "\n$Size=" .. tostring(prepared.bytes)
            .. "\n$ExpectedDigest=" .. win.literal(prepared.sha256) .. "\n$Token=" .. win.literal(token)
            .. "\n$ResultTemp=" .. win.literal(result_temp) .. "\n$Seconds=" .. tostring(lifetime) .. "\n"
            .. win.files .. body
        script_path = store.private_child(writer.directory, ".render-copy.ps1")
        if not store.publish_bytes(script_path, script, 64 * 1024, true) then
            raise("io", "Could not publish the private render copy supervisor.")
        end
        command = win.command(script_path, script, mcp.yield)
    else
        command = "/usr/bin/env -i /usr/bin/perl -e " .. quote(render_copy_helper) .. " -- "
            .. quote(writer.directory) .. " " .. quote(prepared.path) .. " " .. tostring(prepared.bytes) .. " "
            .. quote(prepared.sha256) .. " " .. quote(token) .. " " .. quote(result_temp) .. " " .. tostring(lifetime)
    end
    local _, cancelled = mcp.cancelled()
    if cancelled then
        if script_path then os.remove(script_path) end
        raise("cancelled", copy_errors.cancelled)
    end
    local ok, problem = write_private_json(active, {version = 1, token = token, owner = writer.owner}, true)
    if not ok then
        if script_path then os.remove(script_path) end
        raise("io", problem)
    end
    writer.copy_pending = true
    local cancel_written
    local function request_cancel()
        if writer.copy_pending and not cancel_written then
            cancel_written = write_private_json(cancel_path, {version = 1, token = token}, true)
        end
        return not writer.copy_pending
    end
    if mcp.register_shutdown_hook then mcp.register_shutdown_hook(request_cancel) end
    -- The shell waits only for the background process to be launched. All
    -- directory walking, source I/O and hashing occur in that process.
    if windows then store.windows.launch(command)
    else os.execute(command .. " </dev/null >/dev/null 2>&1 &") end
    local stopping
    while true do
        mcp.yield()
        local _, cancelled = mcp.cancelled()
        if cancelled and not stopping then
            stopping = reaper.time_precise() + 2
            request_cancel()
        end
        local result = reaper.file_exists(result_path) and not reaper.file_exists(active)
            and store.read_private_record(result_path, max_control_bytes)
        if result and result.version == 1 and result.token == token
            and (result.result == "copied" or copy_errors[result.result]) then
            local _, active_state = store.read_private_record(active, max_control_bytes)
            if active_state == "absent" then
                writer.copy_pending = false
                if not os.remove(result_path) or (cancel_written and not os.remove(cancel_path))
                    or (script_path and not os.remove(script_path)) then
                    raise("io", "Could not remove the settled render copy controls.")
                end
                if stopping then raise("cancelled", copy_errors.cancelled) end
                if result.result ~= "copied" then raise(result.result, copy_errors[result.result]) end
                writer.total = prepared.bytes
                return
            end
        end
        if stopping and reaper.time_precise() >= stopping then
            local message = "The render copy did not confirm that its staging writes stopped."
            if mcp.artifact_cancel_unconfirmed then mcp.artifact_cancel_unconfirmed(message) end
            raise("worker_lost", message)
        end
    end
end

local function check_source_project(project, project_id, revision)
    local open, current = pcall(runtime.project_id, project)
    if not open or current ~= project_id
        or (revision and common.project_revision(project) ~= revision) then
        raise("source_changed", "The originating project or its revision changed during artifact export.")
    end
end

local function checkpoint(mcp)
    mcp.yield()
    local _, state = mcp.cancelled()
    if state then raise("cancelled", "The artifact export was cancelled.") end
end

local function validate_source(project, source, check_snapshot_project)
    check(json.is_object(source) and type(source.kind) == "string", "Invalid artifact source.")
    local kind = source.kind
    if kind == "render" then
        local valid, render_id = pcall(common.guid, source.render_id)
        if not valid then raise("invalid_request", "render_id must be a REAPER GUID.") end
        local record = common.render_artifacts and common.render_artifacts[render_id]
        if not record then raise("unavailable", "The legacy render artifact is unavailable in this instance.") end
        if record.project_id ~= runtime.project_id(project) then
            raise("unavailable", "The legacy render belongs to another project.")
        end
        if not (record.expires_unix > os.time()) then
            raise("unavailable", "The legacy render artifact has expired.")
        end
        if not integer(record.frame_count, 1, 9007199254740991) then
            raise("unsupported_format",
                "Only WAVE render outputs with an exact decoded frame count can be exported.")
        end
        if not (integer(record.sample_rate, 1, 768000) and integer(record.channels, 1, 128)) then
            raise("unsupported_format", "The legacy render audio metadata is incomplete.")
        end
        if not (type(record.format) == "string" and #record.format > 0 and #record.format <= 64) then
            raise("unsupported_format", "The legacy render format is unavailable.")
        end
        if not integer(record.bytes, 0, max_payload) then
            raise("limit", "The legacy render exceeds the 268435456-byte managed snapshot limit.")
        end
        if not (type(record.sha256) == "string" and #record.sha256 == 64 and not record.sha256:find("[^0-9a-f]")) then
            raise("corrupt", "The legacy render digest is unavailable.")
        end
        local path = record.path
        local absolute = type(path) == "string" and (windows
            and (path:match("^%a:[/\\]") or path:match("^[/\\][/\\]"))
            or not windows and path:sub(1, 1) == "/")
        if not (absolute and #path <= 4096 and not path:find("[%z\r\n]")) then
            raise("path_denied", "The legacy render certificate has no usable absolute output path.")
        end
        local identity_ok, source_render_id = pcall(common.guid, record.artifact_id)
        if not identity_ok then
            raise("unavailable", "The legacy render certificate has no usable immutable identity.")
        end
        local format = {
            kind = "rendered_audio", native_format = common.utf8_string(record.format),
            frame_count = record.frame_count, sample_rate_hz = record.sample_rate,
            channels = record.channels, source_render_id = source_render_id,
        }
        -- Freeze the producer certificate. Later live-record mutations must not
        -- change the comparison target used after the private copy.
        local snapshot = {
            artifact_id = record.artifact_id, project_id = record.project_id,
            path = record.path, bytes = record.bytes, sha256 = record.sha256,
            format = record.format, sample_rate = record.sample_rate,
            channels = record.channels, frame_count = record.frame_count,
            length_seconds = record.length_seconds, expires_unix = record.expires_unix,
            source_sha256 = record.sha256,
        }
        return "render", snapshot, format, record.bytes
    elseif kind == "midi" then
        local midi = midi_tools()
        local valid = pcall(common.guid, source.take_guid)
        if not valid then raise("invalid_request", "take_guid must be a REAPER GUID.") end
        local resolved, take, summary = pcall(midi.resolve_take, project, source.take_guid)
        if not resolved then raise("unavailable", tostring(take)) end
        local snapshot = midi.capture_export(project, take, summary.take_guid, check_snapshot_project)
        if #snapshot.raw > midi.max_export_bytes then
            raise("limit", "The packed MIDI source exceeds the 16777216-byte artifact limit.")
        end
        return "midi", snapshot, nil, #snapshot.raw
    elseif kind == "waveform" then
        local ok, prepared = pcall(analysis_tools().plan, source)
        if not ok then
            local code, message = artifacts.classify(prepared)
            if code == "io" then code = "invalid_request" end
            raise(code, message)
        end
        return "waveform", prepared, prepared.format, prepared.reserved_bytes
    end
    raise("invalid_request", "Unknown artifact source kind.")
end

local function public_job(record)
    if runtime.public_job then return runtime.public_job(record) end
    local copy = {}
    for key, value in pairs(record) do
        if key ~= "created_unix_ms" then copy[key] = value end
    end
    return copy
end

local function owner_for(project, job)
    return {
        instance_id = context.instance_id, session_id = context.session_id,
        project_id = runtime.project_id(project), job_id = job.record.job_id,
    }
end

local function producer_marker(job, kind, artifact_id, register)
    local existing_marker = job.artifact_producer or (job.record and job.record.artifact_producer)
    if existing_marker and existing_marker.version == 1 and existing_marker.kind == kind then
        for _, existing in ipairs(existing_marker.artifact_ids or {}) do
            if existing == artifact_id then return existing_marker end
        end
        if #(existing_marker.artifact_ids or {}) >= 16 then
            raise("invalid_request", "A job may register at most sixteen artifact IDs.")
        end
    end
    if register then
        local result = register(artifact_id, kind)
        check(result and result.registered == true,
            "The runtime did not persist the private artifact producer identity.")
        return job.artifact_producer
    end
    local marker = job.artifact_producer
    if not marker then
        marker = {version = 1, kind = kind, artifact_ids = json.array()}
        job.artifact_producer = marker
        job.record.artifact_producer = marker
    end
    if marker.kind ~= kind then
        raise("invalid_request", "A job cannot mix artifact producer kinds.")
    end
    for _, existing in ipairs(marker.artifact_ids) do
        if existing == artifact_id then return marker end
    end
    if #marker.artifact_ids >= 16 then
        raise("invalid_request", "A job may register at most sixteen artifact IDs.")
    end
    marker.artifact_ids[#marker.artifact_ids + 1] = artifact_id
    return marker
end

artifacts._producer_marker = producer_marker

local function unmark_producer(job, artifact_id)
    if job and job.record and job.record.artifact_export_request then
        -- The preassigned export identity remains authoritative even if the
        -- whole staging directory has already been removed.
        return
    end
    local marker = job and (job.record and job.record.artifact_producer or job.artifact_producer)
    if not marker or type(marker.artifact_ids) ~= "table" then return end
    for index = #marker.artifact_ids, 1, -1 do
        if marker.artifact_ids[index] == artifact_id then table.remove(marker.artifact_ids, index) end
    end
    if #marker.artifact_ids == 0 then
        job.record.artifact_producer = nil
        job.artifact_producer = nil
    end
end

local function run_export(project, args, mcp, source_kind, prepared, format, reserved)
    local job = mcp.artifact_job
    check(job, "The artifact producer is not running in a managed job.")
    local owner = owner_for(project, job)
    local midi
    if source_kind == "midi" then
        midi = midi_tools()
        midi.verify_export(project, prepared)
        format = midi.export_format(prepared, function() checkpoint(mcp) end)
        check_source_project(project, owner.project_id, args.expected_revision)
        midi.verify_export(project, prepared)
    end
    local sink = artifacts.begin_sink(project, {
        artifact_id = job.record.artifact_export_request and job.record.artifact_export_request.artifact_id,
        producer_kind = source_kind == "render" and "render_copy" or nil,
        owner = owner, reserved_bytes = reserved, expected_bytes = prepared.byte_count or reserved,
        format = format, expected_sha256 = prepared.sha256, source_sha256 = prepared.source_sha256,
        source_path = prepared.source_path,
    })
    job.artifact_deferred = sink
    local ok, result = pcall(function()
        producer_marker(job, "export", sink.artifact_id, mcp.register_artifact)
        if source_kind == "render" then
            copy_render(sink, prepared, mcp)
            check_source_project(project, prepared.project_id, args.expected_revision)
            local live = common.render_artifacts and common.render_artifacts[common.guid(prepared.artifact_id)]
            if not live or live.artifact_id ~= prepared.artifact_id or live.project_id ~= prepared.project_id
                or live.path ~= prepared.path or live.bytes ~= prepared.bytes
                or live.sha256 ~= prepared.sha256
                or live.format ~= prepared.format
                or live.frame_count ~= prepared.frame_count
                or live.sample_rate ~= prepared.sample_rate
                or live.channels ~= prepared.channels
                or live.length_seconds ~= prepared.length_seconds
                or live.expires_unix ~= prepared.expires_unix or live.expires_unix <= os.time() then
                raise("source_changed", "The legacy render certificate changed during the copy.")
            end
            return sink:finish(prepared.sha256, true)
        elseif source_kind == "midi" then
            local raw = prepared.raw
            for cursor = 1, #raw, midi.max_export_block do
                if cursor > 1 then checkpoint(mcp) end
                sink:append(raw:sub(cursor, cursor + midi.max_export_block - 1), midi.max_export_block)
            end
            check_source_project(project, owner.project_id, args.expected_revision)
            midi.verify_export(project, prepared)
            return sink:finish(nil, true)
        elseif source_kind == "waveform" then
            return analysis_tools().export(project, prepared, sink, mcp)
        end
        raise("invalid_request", "Unknown artifact producer.")
    end)
    if not ok then
        if sink.state == "staging" then
            local cleaned, removed = pcall(sink.abort, sink)
            if cleaned and removed then unmark_producer(job, sink.artifact_id) end
        end
        error(result, 0)
    end
    return result
end

function artifacts.start_export(args, target)
    if not json.is_object(args) then raise("invalid_request", "Invalid artifact export arguments.") end
    if not is_id(args.expected_session_id) then
        raise("invalid_request", "expected_session_id must be 32 lowercase hexadecimal characters.")
    end
    if args.expected_session_id ~= context.session_id then
        raise("unavailable", "The artifact export addresses another bridge session.")
    end
    if not is_id(args.request_id) then
        raise("invalid_request", "request_id must be 32 lowercase hexadecimal characters.")
    end
    if type(args.expected_revision) ~= "string" or #args.expected_revision == 0 or #args.expected_revision > 512 then
        raise("invalid_request", "A valid expected_revision is required for an artifact export.")
    end
    local selected, project = pcall(context.target_project, target)
    if not selected then
        local code, message = artifacts.classify(project)
        if code == "io" then code = "unavailable" end
        raise(code, message)
    end
    local deadline = args.deadline_seconds or 600
    if not (finite(deadline) and deadline > 0 and deadline <= 600) then
        raise("invalid_request", "Artifact exports require a deadline from 0 to 600 seconds.")
    end
    if not json.is_object(args.source) then raise("invalid_request", "Invalid artifact source.") end
    local canonical = canonical_arguments(args)
    local filename = store.private_child(request_directory(), args.request_id .. ".json")
    local previous = replay_request(filename, args, project, canonical)
    if previous then return {job = public_job(previous), job_id = previous.job_id} end
    local revision_ok, revision_failure = pcall(common.check_revision, project.pointer,
        args.expected_revision, true)
    if not revision_ok then
        raise("invalid_request", tostring(revision_failure))
    end
    local source_ok, source_kind, prepared, format, reserved =
        pcall(validate_source, project.pointer, args.source, function()
            check_source_project(project.pointer, project.id, args.expected_revision)
        end)
    if not source_ok then
        local code, message = artifacts.classify(source_kind)
        if code == "io" then code = "invalid_request" end
        raise(code, message)
    end
    local request = {
        version = 1, request_id = args.request_id, instance_id = context.instance_id,
        session_id = context.session_id, project_id = project.id, canonical = canonical,
        state = "launching", created_unix_ms = os.time() * 1000, generation = generation(),
        launch_id = random_hex_128(), source_kind = source_kind, artifact_id = artifact_id(),
    }
    local written, failure = write_private_json(filename, request, true)
    if not written then
        -- Another reservation may have won between lookup and publication.
        previous = replay_request(filename, args, project, canonical)
        if previous then return {job = public_job(previous), job_id = previous.job_id} end
        raise("io", failure or "Could not exclusively reserve the artifact export request key.")
    end
    local binding_pending = true
    local started, result = pcall(runtime.start_native_job, project.pointer, {
        deadline_seconds = deadline, read_only = true, cooperative_cancel = true,
        expected_revision = args.expected_revision,
    }, function(mcp)
        local ok, produced = pcall(function()
            -- Native helper writes can suspend the admission handler after it
            -- queues this job. Wait for producer registration and request
            -- binding to settle before checking ownership or touching a source.
            while binding_pending do mcp.yield() end
            local job = mcp.artifact_job.record
            if request.state ~= "job" or request.job_id ~= job.job_id or not same_request(filename, request) then
                raise("unavailable", "The export job could not confirm its original request reservation.")
            end
            if job.artifact_export_request == nil then job.artifact_export_request = request_link(request) end
            if not matches_request_job(request, job) then
                raise("unavailable", "The export job could not confirm its original producer identity.")
            end
            common.check_revision(project.pointer, args.expected_revision, true)
            if source_kind == "waveform" then
                local prepared_ok, resolved = pcall(analysis_tools().prepare, project.pointer, prepared)
                if not prepared_ok then
                    local code, message = artifacts.classify(resolved)
                    if code == "io" then code = "source_changed" end
                    raise(code, message)
                end
                prepared = resolved
            elseif source_kind == "render" then
                if prepared.project_id ~= runtime.project_id(project.pointer) then
                    raise("source_changed", "The legacy render left its originating project.")
                end
            end
            return run_export(project.pointer, args, mcp, source_kind, prepared, format, reserved)
        end)
        if not ok then
            local code, message = artifacts.classify(produced)
            if mcp.artifact_error then mcp.artifact_error(code, message) end
            error(produced, 0)
        end
        return {staged_artifact = produced}
    end)
    if not started then
        local code, message = artifacts.classify(result)
        if message:lower():find("revision", 1, true) then code = "invalid_request" end
        raise(code, message)
    end
    local bound_ok, bound_failure = pcall(function()
        local job = result.job
        if not job or not valid_job_id(job.job_id) or job.instance_id ~= request.instance_id
            or job.session_id ~= request.session_id or job.project_id ~= request.project_id then
            raise("io", "The runtime did not confirm the owning export job identity.")
        end
        local registered, marker = pcall(runtime.register_artifact, job, request.artifact_id, "export")
        if not registered or not marker or marker.registered ~= true or marker.artifact_id ~= request.artifact_id then
            raise("io", "The runtime did not persist the reserved export producer identity.")
        end
        local claimed = request
        local bound = {}
        for field, value in pairs(claimed) do bound[field] = value end
        bound.state, bound.job_id = "job", job.job_id
        written, failure = write_private_json(filename, bound, false, function() return same_request(filename, claimed) end)
        if not written then raise("io", failure or "The export request could not be bound to the admitted job.") end
        request = bound
        export_requests[job.job_id] = bound
        result.job_id = job.job_id
    end)
    -- Release the waiting job on failure too: its existing ownership checks
    -- reject the unbound reservation without starting a producer.
    binding_pending = false
    if not bound_ok then error(bound_failure, 0) end
    return result
end

-- Private test seams for the offline producer suite. The bridge dispatcher
-- never exposes this module directly as a tool table.
artifacts._run_export = run_export
artifacts._usage = usage
artifacts._canonical_arguments = canonical_arguments
artifacts._generation = generation

-- Attach writer methods to one managed Lua job. A writer is deliberately scoped
-- to that job and is not reachable from another job or from typed scripts.
local function attach_writer_api(api, project, job, record)
    local active, aborted
    local function check_job()
        check(job and not job.finishing, "Artifact writers are available only inside an active managed job.")
    end
    api.artifact_begin = function(reserve_bytes)
        check_job()
        check(not (active and active.writer and active.writer.state == "staging"),
            "A job may have only one active binary artifact writer.")
        check(not job.binary_artifact_finished, "A job may publish only one binary artifact.")
        check(integer(reserve_bytes, 0, max_payload),
            "reserve_bytes must be an integer from 0 to 268435456.")
        local writer = artifacts.begin_sink(project, {
            owner = owner_for(project, job), reserved_bytes = reserve_bytes,
            expected_bytes = reserve_bytes, format = {kind = "binary", media_type = "application/octet-stream"},
        })
        local marked, mark_failure = pcall(producer_marker, job, "binary", writer.artifact_id,
            api.register_artifact)
        if not marked then
            pcall(writer.abort)
            error(mark_failure, 0)
        end
        active = {writer = writer, id = writer_id()}
        job.artifact_writer = writer
        return active.id
    end
    local function selected(value)
        if active and type(value) == "string" and value == active.id then
            if active.writer and active.writer.state == "staging" then return active.writer end
            if active.finished then
                check(false, "The artifact writer is already finished.")
            end
        end
        if aborted == value then check(false, "The artifact writer is already aborted.") end
        check(false, "The artifact writer belongs to another job or is no longer open.")
    end
    api.artifact_append = function(id, bytes)
        check_job()
        return selected(id):append(bytes, max_binary_block)
    end
    api.artifact_finish = function(id)
        check_job()
        local writer = selected(id)
        check(not job.binary_artifact_finished, "A job may publish only one binary artifact.")
        local descriptor = writer:finish(nil, true)
        job.binary_artifact_finished = descriptor
        job.artifact_deferred = writer
        job.artifact_writer = nil
        active = {id = id, finished = true}
        return descriptor
    end
    api.artifact_abort = function(id)
        check_job()
        if active and active.id == id then
            if not active.writer then
                check(false, "A finished artifact writer cannot be aborted.")
            end
            check(active.writer:abort(), "Could not remove the private binary staging directory.")
            unmark_producer(job, active.writer.artifact_id)
            job.artifact_writer = nil
            aborted, active = id, nil
            return true
        end
        if aborted == id then return true end
        check(false, "The artifact writer belongs to another job.")
    end
    api.artifact_error = function(code, message)
        check_job()
        code, message = artifacts.classify("ARTIFACT[" .. tostring(code) .. "]:" .. tostring(message))
        check(type(code) == "string" and #code <= 64 and type(message) == "string" and #message <= 512,
            "Invalid artifact error.")
        record.artifact_error = {code = code, message = message}
    end
    -- A requested cancellation is published as cancelled only after the owned
    -- worker exits. Unconfirmed ownership becomes lost instead of claiming a
    -- clean stop.
    api.artifact_cancel_unconfirmed = function(message)
        check_job()
        message = tostring(message or "The artifact worker exit was not confirmed.")
        if #message > 512 then message = message:sub(1, 512) end
        job.cancel_state, job.cancel_error = "lost", message
        record.artifact_error = {code = "worker_lost", message = message}
    end
end

function artifacts.attach_job_api(api, project, job, record)
    attach_writer_api(api, project, job, record)
end

function artifacts.finalize_job(job, state)
    if not job then return end
    local request = export_requests[job.record.job_id]
    export_requests[job.record.job_id] = nil
    if request and job.record.artifact_export_request == nil then
        job.record.artifact_export_request = request_link(request)
    end
    local writer = job.artifact_writer
    if writer then
        if state == "completed" then
            if writer.state == "staging" then
                check(writer:abort(), "Could not remove the unfinished binary staging directory.")
                unmark_producer(job, writer.artifact_id)
            end
        else
            local cleaned, removed = pcall(writer.discard, writer)
            if cleaned and removed then unmark_producer(job, writer.artifact_id) end
        end
        job.artifact_writer = nil
    end
    local deferred = job.artifact_deferred
    if deferred then
        if state == "completed" then
            deferred:publish_staged()
        else
            local cleaned, removed = pcall(deferred.discard, deferred)
            if cleaned and removed then unmark_producer(job, deferred.artifact_id) end
        end
    end
    job.artifact_deferred = nil
    if request then
        preserve_export_termination(job.record, request, state, deferred and deferred.copy_pending)
    end
end

function artifacts.start_audio_analysis(args, target)
    local legacy = context.workflow_handler("start_audio_analysis")
    check(type(legacy) == "function", "The legacy audio analysis handler is unavailable.")
    local project = context.target_project(target)
    common.check_revision(project.pointer, args.expected_revision, false)
    if not analysis_tools().should_use_worker(args, target) then
        -- Threshold probing may itself create an accessor and advance the host
        -- state counter. The caller revision was already checked immediately
        -- above, so hand the legacy handler an internal post-probe revision
        -- instead of the now-stale caller token.
        local legacy_args = args
        if args.expected_revision ~= nil then
            legacy_args = {}
            for key, value in pairs(args) do legacy_args[key] = value end
            legacy_args.expected_revision = common.project_revision(project.pointer)
        end
        if context.runtime.with_target then
            return context.runtime.with_target(target, function(pointer)
                return legacy(pointer, legacy_args)
            end)
        end
        return legacy(project.pointer, legacy_args)
    end
    if context.runtime.with_target then
        return context.runtime.with_target(target, function()
            return analysis_tools().start_legacy_job(args, target)
        end)
    end
    return analysis_tools().start_legacy_job(args, target)
end

return artifacts
