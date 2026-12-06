-- Offline Windows bridge-fs store contract through the real native helper.
-- The fixture launches the trusted local test binary directly; it does not
-- launch REAPER and is not release provenance evidence.
if package.config:sub(1, 1) ~= "\\" then return end
local root = assert(os.getenv("MCP_REAPER_ROOT"))
local spool = assert(os.getenv("MCP_REAPER_TEST_SPOOL"))
local H = assert(loadfile(root .. "/tests/fixtures/provider-contracts/harness.lua"))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()
local reaper_object, fake_state = fake.new()
_G.reaper = reaper_object
-- The synthetic clock advances per call, which is not a wall-clock deadline.
reaper.time_precise = os.clock
local function read_file(path)
    local file = io.open(path, "rb")
    if not file then return nil end
    local body = file:read("*a")
    file:close()
    return body
end
local function exists(path)
    local file = io.open(path, "rb")
    if file then file:close(); return true end
    return false
end
reaper.file_exists = exists
math.randomseed(os.time() + math.floor(os.clock() * 1000000))
local function new_id()
    return string.format("%08x%08x%08x%08x", math.random(0, 0xffffffff),
        math.random(0, 0xffffffff), math.random(0, 0xffffffff), math.random(0, 0xffffffff))
end
local instance, session = new_id(), new_id()
local store = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))(
    H.json, H.check, spool, instance, session)
local bridge = assert(loadfile(H.bridge .. "mcp_reaper_bridge_fs.lua"))(
    H.json, H.check, {new_id = new_id})
local binary = os.getenv("MCP_REAPER_BRIDGE_FS_BINARY") or (root .. "\\target\\debug\\mcp-reaper.exe")
H.check(exists(binary), "The trusted bridge-fs test binary is unavailable: " .. binary)
local host_pid, host_start = store.process_id, store.process_start
H.check(host_pid and host_start, "The fixture host process identity is unavailable.")
H.check(store.heartbeat(false), "A fresh private spool could not publish its bootstrap manifest.")
local nonce = new_id()
local helper_pid

local function launch_helper()
    local command = 'start "" /b "' .. binary .. '" bridge-fs --protocol 1'
        .. ' --bridge-dir "' .. spool .. '" --instance-id ' .. instance
        .. ' --session-id ' .. session .. ' --reaper-pid ' .. host_pid
        .. ' --reaper-start-filetime ' .. host_start .. ' --nonce ' .. nonce
        .. ' > "' .. spool .. '\\helper.log" 2>&1'
    local ok, _, code = os.execute(command)
    H.check(ok == true or code == 0, "Could not start the bridge-fs test helper.")
end

local function ready_path()
    return spool .. "\\instances\\" .. instance .. "\\bridge-fs-v1\\" .. session .. "\\ready.json"
end

local function wait_ready(previous_helper)
    local deadline = os.clock() + 15
    repeat
        local body = read_file(ready_path())
        if body then
            local ok, value = pcall(H.json.decode, body)
            if ok and H.json.is_object(value) and value.helper
                and value.helper.process_id ~= previous_helper then
                helper_pid = value.helper.process_id
                return value
            end
        end
        local spin = 0
        for index = 1, 20000 do spin = spin + index end
    until os.clock() > deadline
    error("The bridge-fs helper did not publish ready.json.")
end

local function kill_helper()
    if helper_pid then
        os.execute('taskkill /PID ' .. tostring(helper_pid) .. ' /F >NUL 2>NUL')
        helper_pid = nil
    end
end

launch_helper()
local ready = wait_ready(nil)
H.check(ready.build_generation.version == store.bridge_version,
    "The helper build generation does not match the bridge.")
local wrong = bridge.new(store)
wrong.nonce = ("0"):rep(32)
H.check(not wrong:attach(), "A stale ready nonce authorized attachment.")
local stale = {}
for key, value in pairs(store) do stale[key] = value end
stale.process_start = tostring(tonumber(host_start) + 1)
local stale_client = bridge.new(stale)
stale_client.nonce = nonce
H.check(not stale_client:attach(), "A stale host tuple authorized attachment.")
local wrong_build = {}
for key, value in pairs(store) do wrong_build[key] = value end
wrong_build.bridge_version = "0.0.0"
local wrong_build_client = bridge.new(wrong_build)
wrong_build_client.nonce = nonce
H.check(not wrong_build_client:attach(), "A stale build generation authorized attachment.")
local client = bridge.new(store)
client.nonce = nonce
store.bridge_fs = client
H.check(client:attach(), client.last_error or "The authenticated helper mailbox did not attach.")
H.check(client:attached() and client:enabled(), "The attached helper did not report fast mode.")

local maximum_step = 0
local function step()
    local started = os.clock()
    local progressed = client:step()
    maximum_step = math.max(maximum_step, os.clock() - started)
    return progressed
end

local function run(operation, ...)
    local co = coroutine.create(operation)
    local arguments = table.pack(...)
    local results = table.pack(coroutine.resume(co, table.unpack(arguments, 1, arguments.n)))
    while coroutine.status(co) ~= "dead" do
        H.check(results[1], tostring(results[2]))
        local value = results[2]
        H.check(type(value) == "table" and value.__mcp_bridge_fs_wait_v1 == true,
            "The store yielded an unknown wait value.")
        local ticket = value.ticket
        local deadline = os.clock() + 15
        while not ticket.ready do
            step()
            H.check(os.clock() <= deadline, "A bridge-fs ticket did not settle.")
        end
        results = table.pack(coroutine.resume(co))
    end
    if not results[1] then error(results[2], 0) end
    return table.unpack(results, 2, results.n)
end

local function settle(ticket, seconds)
    local deadline = os.clock() + (seconds or 10)
    while not ticket.ready do
        step()
        H.check(os.clock() <= deadline, "A bridge-fs ticket did not settle.")
    end
end

local function settle_tick()
    local ticket = client.pending_tick
    if ticket then settle(ticket) end
    local response = client:consume_tick()
    H.check(response == nil or response.status == "applied", "A native tick was not applied.")
    return response
end

-- Queue ownership: FIFO tickets keep their own replies, including when a
-- heartbeat request is queued behind them.
local first_ticket = client:enqueue("status", {}, {timeout_ms = 5000, retries = 0})
local second_ticket = client:enqueue("status", {}, {timeout_ms = 5000, retries = 0})
local status_ticket = client:enqueue("status", {}, {timeout_ms = 5000, retries = 0})
H.check(store.heartbeat(false), "The store could not enqueue a native heartbeat.")
settle(first_ticket)
settle(second_ticket)
settle(status_ticket)
settle(client.pending_tick)
client:consume_tick()
H.check(first_ticket.response and first_ticket.response.status == "applied"
    and first_ticket.response.request_id == first_ticket.request_id,
    "The first queued status reply was stolen or invalid: "
        .. H.json.encode(first_ticket.response or first_ticket.error or {}))
H.check(second_ticket.response and second_ticket.response.request_id == second_ticket.request_id
    and second_ticket.response.seq > first_ticket.response.seq,
    "The second queued status reply was stolen or out of order.")
H.check(status_ticket.response and status_ticket.response.op == "status",
    "A heartbeat reply settled a status ticket.")
local retry_id = new_id()
local retry_first = client:enqueue("status", {}, {request_id = retry_id, timeout_ms = 5000, retries = 0})
settle(retry_first)
local retry_second = client:enqueue("status", {}, {request_id = retry_id, timeout_ms = 5000, retries = 0})
settle(retry_second)
H.check(retry_first.response and retry_second.response
    and retry_second.response.request_id == retry_id
    and retry_second.response.status == "applied"
    and retry_second.request_id == retry_first.request_id,
    "An identical request-ID retry did not retain its native reply identity.")
local manifest = run(function() return store.manifest(instance) end)
H.check(manifest and manifest.session_id == session and type(manifest.heartbeat_unix_ms) == "number"
    and manifest.heartbeat_unix_ms > 0, "The native tick did not update the bound manifest heartbeat.")
H.check(store.mode() == "fast", "The store did not report attached fast mode.")

-- Real typed metadata writes/reads, including a 2 MiB journal through bounded
-- stream chunks and a matching opaque identity.
local owner = {instance_id = instance, session_id = session,
    project_id = new_id(), job_id = instance .. "-" .. new_id()}
local job_path = store.directory .. "\\jobs\\" .. owner.job_id .. ".json"
local record = {instance_id = instance, session_id = session, project_id = owner.project_id,
    job_id = owner.job_id, state = "running", payload = "hello"}
H.check(run(function() return store.publish_private_record(job_path, record, nil, owner) end),
    "A native job record write failed: " .. tostring(store.last_fast_error))
local decoded = run(function() return store.read_private_record(job_path) end)
H.check(decoded and decoded.payload == "hello", "The native job record read did not round-trip.")
local valid_job = {instance_id = instance, session_id = session, project_id = owner.project_id,
    job_id = owner.job_id, state = "running", log = "", log_truncated = false,
    created_unix_ms = os.time() * 1000, wire_version = 1}
H.check(run(function() return store.write_job(valid_job) end), "The native job journal write failed.")
local job_read = run(function() return store.read_job(owner.job_id) end)
H.check(job_read and job_read.job_id == owner.job_id and job_read.state == "running",
    "The native job journal did not read back through the normal Store API.")

-- Metadata performance: 20 warmups and 200 real read/tick round trips.
local read_total, tick_total, read_max, tick_max = 0, 0, 0, 0
local function one_sample()
    local started = os.clock()
    local value = run(function() return store.read_private_record(job_path) end)
    local middle = os.clock()
    H.check(value and value.job_id == owner.job_id and value.state == "running",
        "A measured metadata read failed.")
    H.check(store.heartbeat(false, true), "A measured heartbeat tick could not be queued.")
    settle_tick()
    local finished = os.clock()
    read_total, tick_total = read_total + (middle - started), tick_total + (finished - middle)
    read_max, tick_max = math.max(read_max, middle - started), math.max(tick_max, finished - middle)
    return finished - started
end
local function pace()
    local until_clock = os.clock() + 0.050
    repeat until os.clock() >= until_clock
end
for _ = 1, 20 do one_sample(); pace() end
local samples = {}
for index = 1, 200 do samples[index] = one_sample(); pace() end
table.sort(samples)
local function percentile(fraction)
    return samples[math.max(1, math.ceil(#samples * fraction))]
end
local p95, maximum = percentile(0.95), samples[#samples]
print(string.format("Bridge-fs metadata samples: p95 %.1f ms max %.1f ms "
    .. "(target p95/callback <= 50 ms; read avg %.1f tick avg %.1f)",
    1000 * p95, 1000 * maximum, 1000 * read_total / 220, 1000 * tick_total / 220))
print(string.format("Bridge-fs phase maxima: read %.1f ms tick %.1f ms; callback step max %.1f ms",
    1000 * read_max, 1000 * tick_max, 1000 * maximum_step))
H.check(p95 <= 0.050 and maximum_step <= 0.050,
    string.format("Metadata/callback budget exceeded: p95 %.1f callback max %.1f",
        1000 * p95, 1000 * maximum_step))
-- A single durable tick can wait on host filesystem scheduling; retain a hard
-- upper safety bound while reporting the raw maximum above.
H.check(maximum <= 0.250,
    string.format("Metadata maximum exceeded the hard 250 ms safety bound: %.1f", 1000 * maximum))

local big_id = instance .. "-" .. new_id()
local big_path = store.directory .. "\\jobs\\" .. big_id .. ".json"
local big_owner = {instance_id = instance, session_id = session,
    project_id = owner.project_id, job_id = big_id}
local big = string.rep("0123456789abcdef", 131072)
H.check(#big == 2 * 1024 * 1024, "The fixture metadata journal is not 2 MiB.")
local big_ok, big_failure = run(function()
    return store.publish_bytes(big_path, big, 2 * 1024 * 1024, true, big_owner)
end)
H.check(big_ok, "A 2 MiB native journal write failed: " .. tostring(big_failure or store.last_fast_error))
local roundtrip = run(function() return store.read_bytes(big_path, 2 * 1024 * 1024) end)
if roundtrip ~= big then
    local at
    for index = 1, math.min(#(roundtrip or ""), #big) do
        if roundtrip:byte(index) ~= big:byte(index) then at = index; break end
    end
    error(("The 2 MiB native journal did not round-trip (#got=%d #want=%d first_difference=%s)")
        :format(#(roundtrip or ""), #big, tostring(at)), 0)
end
local inventory_state, inventory = run(function()
    return store.scoped_inventory(store.directory .. "\\jobs", 4096)
end)
H.check(inventory_state == "readable" and inventory[big_id .. ".json"],
    "The native jobs inventory did not contain the journal.")
local conflict = run(function()
    return client:await("read_batch", {
        refs = H.json.array({{ref = {kind = "job_record", job_id = big_id},
            offset = 0, max_bytes = 16, expected_identity = "bfs1:0000000000000000:0000000000000000:0000000000000000:0000000000000000:0000000000000000"}}),
        inventory_limit = 1,
    }, {timeout_ms = 5000, retries = 0})
end)
H.check(conflict.status == "contested" and conflict.result.reads[1].error.code == "identity_conflict",
    "A mismatched native identity was not contested.")
H.check(not run(function()
    return store.publish_bytes(spool .. "\\unknown.json", "outside", 128, true)
end), "An unknown fast-mode destination did not fail closed.")
H.check(not exists(spool .. "\\unknown.json"), "A rejected destination was created.")

-- Artifact staging, durable payload seal and native discard.
local artifact_id = "art1_" .. new_id()
local artifact_dir = store.artifact_directory(artifact_id)
H.check(run(function() return store.exclusive_directory(artifact_dir, owner) end),
    "The native artifact staging reservation failed.")
local reservation = {version = 1, state = "staging", artifact_id = artifact_id,
    owner = owner, job_id = owner.job_id, producer_kind = "binary"}
H.check(run(function()
    return store.publish_bytes(artifact_dir .. "\\reservation.json", H.json.encode(reservation), 16384, true, owner)
end), "The native artifact reservation write failed: " .. tostring(store.last_fast_error))
run(function()
    local stream, failure = store.open_private_stream(artifact_dir .. "\\payload.part", owner,
        {mode = "create_new"})
    H.check(stream, failure or "The native artifact payload stream did not open.")
    local written, problem = stream:write(string.rep("p", 70000))
    H.check(written, problem or "The native artifact payload append failed.")
    H.check(stream:close(), "The native artifact stream did not close.")
    local sealed, seal_failure = stream:seal(70000)
    H.check(sealed, seal_failure or "The native artifact payload seal was not durable.")
end)
H.check(run(function() return store.read_bytes(artifact_dir .. "\\payload", 70000) end) == string.rep("p", 70000),
    "The sealed native artifact payload has different bytes.")
H.check(run(function() return store.remove_artifact_staging(artifact_id, owner) end),
    "The native artifact staging discard failed.")
H.check(run(function() return store.scoped_inventory(artifact_dir, 32) end) == "absent",
    "The discarded artifact staging directory still exists.")

-- Render-copy terminal residue is admitted only with the exact owner proof and
-- token terminal result; a live active marker pins the directory.
local render_id = "art1_" .. new_id()
local render_dir = store.artifact_directory(render_id)
local token = new_id()
H.check(run(function() return store.exclusive_directory(render_dir, owner) end),
    "The render-copy staging reservation failed.")
H.check(run(function()
    return store.publish_bytes(render_dir .. "\\reservation.json", H.json.encode({version = 1,
        artifact_id = render_id, owner = owner, producer_kind = "render_copy"}), 16384, true, owner)
end), "The render-copy reservation write failed.")
H.check(run(function()
    return store.publish_bytes(render_dir .. "\\.render-copy.ps1", "residue", 128, true, owner)
end), "The render-copy helper residue write failed.")
H.check(run(function()
    return store.publish_bytes(render_dir .. "\\staged.json." .. token .. ".tmp",
        H.json.encode({version = 1, token = token, result = "path_denied"}), 16384, true, owner)
end), "The render-copy terminal result write failed.")
H.check(run(function() return store.remove_artifact_staging(render_id, owner) end),
    "A settled render-copy residue was not admitted.")
local active_id = "art1_" .. new_id()
local active_dir = store.artifact_directory(active_id)
local active_token = new_id()
H.check(run(function() return store.exclusive_directory(active_dir, owner) end),
    "The active render-copy reservation failed.")
H.check(run(function()
    return store.publish_bytes(active_dir .. "\\reservation.json", H.json.encode({version = 1,
        artifact_id = active_id, owner = owner, producer_kind = "render_copy"}), 16384, true, owner)
end), "The active render-copy reservation write failed.")
H.check(run(function()
    return store.publish_bytes(active_dir .. "\\staged.json." .. active_token .. ".tmp",
        H.json.encode({version = 1, token = active_token, result = "io"}), 16384, true, owner)
end), "The active render-copy result write failed.")
H.check(run(function()
    return store.publish_bytes(active_dir .. "\\.render-copy-active",
        H.json.encode({version = 1, token = active_token, owner = owner}), 16384, true, owner)
end), "The active render-copy marker write failed.")
H.check(not run(function() return store.remove_artifact_staging(active_id, owner) end),
    "A live render-copy marker did not pin the staging directory.")
H.check(run(function() return store.scoped_inventory(active_dir, 32) end) == "readable",
    "A contested render-copy directory was removed.")

-- Worker exit probe and native cleanup.
local worker_job = instance .. "-" .. new_id()
local worker_dir = store.worker_directory(worker_job)
local worker_owner = {instance_id = instance, session_id = session,
    project_id = owner.project_id, job_id = worker_job}
H.check(run(function() return store.exclusive_directory(worker_dir, worker_owner) end),
    "The native worker directory reservation failed: " .. tostring(store.last_fast_error))
H.check(run(function()
    return store.publish_control(worker_dir, "request.json",
        {protocol = 1, event = "capture", owner = worker_owner})
end), "The native worker request write failed.")
H.check(store.publish_bytes(worker_dir .. "\\worker.exit", "0\n", 16, true),
    "The worker exit fixture write failed.")
H.check(run(function() return store.worker_exit_confirmed(worker_job, worker_owner) end),
    "The native worker exit probe did not confirm the exact owner.")
H.check(run(function() return store.remove_worker_directory(worker_job, worker_owner) end),
    "The native worker cleanup did not remove the exact owned directory.")
H.check(not exists(worker_dir), "The cleaned worker directory still exists.")

-- PCM blocks are written and sealed by the native stream operation.
local pcm_job = instance .. "-" .. new_id()
local pcm_dir = store.worker_directory(pcm_job)
local pcm_owner = {instance_id = owner.instance_id, session_id = owner.session_id,
    project_id = owner.project_id, job_id = pcm_job}
H.check(run(function() return store.exclusive_directory(pcm_dir, pcm_owner) end),
    "The PCM worker directory reservation failed.")
local pcm_bytes = string.rep("q", 100000)
H.check(run(function() return store.write_worker_pcm(pcm_dir, 0, pcm_owner, pcm_bytes) end),
    "The native PCM block stream failed.")
H.check(read_file(pcm_dir .. "\\block-0.pcm") == pcm_bytes,
    "The sealed native PCM block has different bytes.")

-- Helper loss is an explicit uncertain failure, never success. The same
-- session is then reloaded and drained with the canonical retirement proof.
local old_helper = helper_pid
kill_helper()
local lost = client:enqueue("status", {}, {timeout_ms = 400, retries = 0})
local loss_deadline = os.clock() + 5
while not lost.ready and os.clock() < loss_deadline do step() end
H.check(lost.ready and lost.error and lost.error.code == "timeout"
    and lost.error.uncertain == true and lost.response == nil,
    "Lost helper work was not settled as an uncertain timeout.")
client:close()
local spin = 0
for index = 1, 100000 do spin = spin + index end
-- A reload is a new bridge session; a drained or lost mailbox is never
-- resurrected, and the manifest generation is rebound before the helper runs.
session = new_id()
nonce = new_id()
store = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))(
    H.json, H.check, spool, instance, session)
host_pid, host_start = store.process_id, store.process_start
H.check(store.heartbeat(false), "The reloaded generation could not publish its manifest.")
launch_helper()
wait_ready(old_helper)
local reloaded = bridge.new(store)
reloaded.nonce = nonce
store.bridge_fs = reloaded
client = reloaded
H.check(reloaded:attach(), reloaded.last_error or "The reloaded helper did not attach.")
H.check(store.heartbeat(true), "The reloaded helper could not enqueue the stopping heartbeat.")
local drained = run(function()
    return reloaded:await("drain", {reason = "shutdown", retire_generation_reason = "shutdown"},
        {timeout_ms = 8000, retries = 0})
end)
H.check(drained and drained.status == "draining" and drained.result
    and drained.result.writes_stopped == true and drained.result.retired == true,
    "The native drain did not confirm stopped writes.")
H.check(store.retire_generation("shutdown"),
    "The canonical native retirement proof was not observed by the Store API.")
local proof = read_file(store.retired_generation_path(session))
local proof_record = proof and H.json.decode(proof)
H.check(proof_record and proof_record.writes_stopped == true
    and proof_record.reason == "shutdown",
    "The native drain did not publish the canonical retirement proof.")
print("Windows bridge-fs store contract passed")
