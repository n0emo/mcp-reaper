-- Offline bridge-fs wire/takeover integration fixture.
--
-- This uses the real Lua bridge-fs client, the real runtime store and a bounded
-- in-process fake helper that speaks the pinned request/response slot format.
-- It is not native REAPER or native-helper qualification.
local root = assert(os.getenv("MCP_REAPER_ROOT"), "MCP_REAPER_ROOT is required")
local spool = assert(os.getenv("MCP_REAPER_TEST_SPOOL"), "MCP_REAPER_TEST_SPOOL is required")
local H = assert(loadfile(root .. "/tests/fixtures/provider-contracts/harness.lua"))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()
local json = H.json
local separator = package.config:sub(1, 1)
local windows = separator == "\\"
local bridge = assert(loadfile(H.bridge .. "mcp_reaper_bridge_fs.lua"))(json, H.check, {
    new_id = function() return ("a"):rep(32) end,
})
local magic, header_bytes = "MCPBFS1\n", 256
local status_codes = {applied = 0, absent = 1, contested = 2, busy = 3, error = 4, draining = 5}

local function path(...)
    return table.concat({...}, "/")
end

local function read_json(filename)
    local file = io.open(filename, "rb")
    if not file then return nil end
    local source = file:read("*a")
    file:close()
    local ok, value = pcall(json.decode, source)
    return ok and value or nil
end

local function write_json(filename, value)
    local file = assert(io.open(filename, "wb"))
    assert(file:write(json.encode(value)))
    assert(file:close())
end

local function make_directory(directory)
    if windows then
        local native = directory:gsub("/", "\\")
        os.execute('cmd.exe /D /C if not exist "' .. native .. '" mkdir "' .. native .. '" >NUL 2>NUL')
    else
        os.execute("mkdir -p " .. ("'" .. directory:gsub("'", "'\\''") .. "'"))
    end
end

local function make_slot(filename, size)
    local file = assert(io.open(filename, "wb"))
    assert(file:seek("set", size - 1))
    assert(file:write("\0"))
    assert(file:close())
end

local function frame(sequence, body, kind, status, nonce, request_id)
    local encoded = magic
        .. string.pack("<I4I4I8I8I4I4", 1, header_bytes, sequence, #body, bridge.crc32(body), 0)
        .. string.pack("<BBI2I4", kind, status, 0, 0)
        .. nonce .. request_id .. string.rep("\0", 144)
    local checksum = bridge.crc32(encoded)
    return encoded:sub(1, 36) .. string.pack("<I4", checksum) .. encoded:sub(41)
end

local function fresh(name)
    local reaper, state = fake.new()
    _G.reaper = reaper
    local project = state.add_project("helper-" .. name, "/fixture/" .. name .. ".rpp")
    state.active_project = project
    project.active = true
    return reaper, state
end

local function load_runtime(name)
    local reaper, state = fresh(name)
    local runtime = assert(loadfile(H.bridge .. "mcp_reaper_runtime.lua"))(
        json, H.check, H.common(), spool .. "/" .. name, H.bridge)
    return runtime, reaper, state
end

local function attach_helper(runtime)
    local store, helper = runtime.store, runtime.bridge_fs
    -- Publish the old generation manifest before the mailbox attaches.
    H.check(store.heartbeat(false), "could not publish the initial old manifest")
    local mailbox = helper:mailbox_path()
    make_directory(mailbox)
    make_slot(path(mailbox, "request.slot"), header_bytes + bridge.REQUEST_CAPACITY)
    make_slot(path(mailbox, "response.slot"), header_bytes + bridge.RESPONSE_CAPACITY)
    write_json(path(mailbox, "ready.json"), {
        schema = "mcp-reaper-bridge-fs-ready-v1", protocol = 1,
        nonce = helper.nonce, instance_id = store.instance_id, session_id = store.session_id,
        build_generation = {version = store.bridge_version},
        host = {
            process_id = tonumber(store.process_id), creation_filetime = tostring(store.process_start),
            process_start_kind = "windows-creation-handle",
        },
        helper = {process_id = 4242, started_unix_ms = 1},
        mailbox = {
            relative = "instances/" .. store.instance_id .. "/bridge-fs-v1/" .. store.session_id,
            request = "request.slot", response = "response.slot",
            header_bytes = header_bytes, request_capacity = bridge.REQUEST_CAPACITY,
            response_capacity = bridge.RESPONSE_CAPACITY,
        },
    })
    H.check(helper:attach(), "real bridge-fs client could not attach to the fake helper: "
        .. tostring(helper.last_error))
    helper.candidate_missing = false
    H.check(runtime.async_available(), "attached fake helper did not enable the deferred client")
    return helper
end

-- A bounded in-process helper. It validates the current generation manifest
-- before every operation, as the native contract requires.
local function helper_driver(runtime)
    local store, helper = runtime.store, runtime.bridge_fs
    local self = {last_sequence = 0, operations = {}, writes = 0, manifest = nil}
    local manifest_path = path(store.instances_directory, store.instance_id .. ".json")

    local function current_manifest()
        return read_json(manifest_path)
    end
    self.manifest_path = manifest_path
    function self:manifest_bytes()
        local file = io.open(manifest_path, "rb")
        if not file then return nil end
        local bytes = file:read("*a")
        file:close()
        return bytes
    end
    function self:read_manifest()
        return current_manifest()
    end
    function self:write_manifest(value)
        write_json(manifest_path, value)
        self.writes = self.writes + 1
    end
    function self:respond(sequence, request_id, nonce, status, result, error_value)
        local value = {
            protocol = 1, nonce = nonce, session_id = store.session_id, seq = sequence,
            request_id = request_id, status = status,
        }
        if result then value.result = result end
        if error_value then value.error = error_value end
        local body = json.encode(value)
        helper.response_slot:seek("set", header_bytes)
        assert(helper.response_slot:write(body))
        assert(helper.response_slot:flush())
        helper.response_slot:seek("set", 0)
        assert(helper.response_slot:write(frame(sequence, body, 2, status_codes[status], nonce, request_id)))
        assert(helper.response_slot:flush())
    end
    function self:process()
        if self.exited then return false end
        helper.request_slot:seek("set", 0)
        local header = helper.request_slot:read(header_bytes)
        if not header or header:sub(1, 8) ~= magic then return false end
        local protocol, length, sequence, body_length, _, _ = string.unpack("<I4I4I8I8I4I4", header, 9)
        if protocol ~= 1 or length ~= header_bytes or sequence <= self.last_sequence
            or body_length > bridge.REQUEST_CAPACITY then return false end
        local body = helper.request_slot:read(body_length)
        if type(body) ~= "string" or #body ~= body_length then return false end
        local decoded, request = pcall(json.decode, body)
        if not decoded or not json.is_object(request) then return false end
        local request_id, nonce = header:sub(81, 112), header:sub(49, 80)
        self.last_sequence = sequence
        self.operations[#self.operations + 1] = true

        local manifest = current_manifest()
        if not manifest or manifest.instance_id ~= store.instance_id
            or manifest.session_id ~= store.session_id then
            -- Native generation fence: an old generation may never mutate the
            -- replacement manifest. The helper exits without writing.
            self:respond(sequence, request_id, nonce, "error", nil, {
                code = "stale_generation",
                message = "The bridge generation no longer owns this manifest.",
            })
            return true
        end
        if request.op == "tick" and request.tick_unix_ms == 0 then
            local updated = {}
            for key, value in pairs(manifest) do updated[key] = value end
            updated.heartbeat_unix_ms = 0
            self:write_manifest(updated)
            self:respond(sequence, request_id, nonce, "applied", {
                tick_seq = request.tick_seq, heartbeat_unix_ms = 0,
            })
            return true
        elseif request.op == "drain" then
            local retire_reason = request.retire_generation_reason
            if retire_reason then
                if manifest.heartbeat_unix_ms ~= 0 then
                    self:respond(sequence, request_id, nonce, "error", nil, {
                        code = "contested",
                        message = "A retirement drain requires the acknowledged stopping heartbeat.",
                    })
                    return true
                end
                local proof = {
                    version = 1, instance_id = store.instance_id, session_id = store.session_id,
                    process_id = store.process_id, process_start = store.process_start,
                    process_start_kind = store.process_start_kind,
                    retired_unix_ms = os.time() * 1000, writes_stopped = true,
                    reason = retire_reason,
                }
                local proof_path = store.retired_generation_path(store.session_id)
                make_directory(store.retired_generations_directory)
                write_json(proof_path, proof)
            end
            self:respond(sequence, request_id, nonce, "draining", {reason = retire_reason})
            return true
        end
        self:respond(sequence, request_id, nonce, "applied", {})
        return true
    end
    return self
end

local function pump_shutdown(runtime, helper, limit)
    local passes = 0
    for _ = 1, limit or 16 do
        local status = runtime.step_shutdown()
        helper:process()
        passes = passes + 1
        if status == "done" or status == "error" then return status, passes end
    end
    return "bounded", passes
end

if not windows then
    print("PASS\thelper takeover integration skipped on non-Windows hosts")
    print("SUMMARY\truntime-helper-takeover\t1 passed\t0 failed")
    os.exit(0)
end

H.case("real client normal tick(0)+drain completes across deferred turns", function()
    local runtime = load_runtime("helper-normal")
    local helper = attach_helper(runtime)
    local driver = helper_driver(runtime)
    local manifest_before = driver:read_manifest()
    H.check(manifest_before.session_id == runtime.session_id, "initial manifest session is not the runtime")

    runtime.begin_shutdown("shutdown")
    local status, passes = pump_shutdown(runtime, driver, 16)
    H.check(status == "done", "normal shutdown did not complete over the real wire: " .. tostring(status))
    H.check(passes > 1, "normal shutdown was not driven across actual deferred turns")
    local state = runtime.shutdown_state
    H.check(state.stopping_ack and state.drain_ack and not state.uncertain,
        "normal shutdown did not confirm both durable acknowledgements")
    runtime.finish_shutdown()

    local manifest = driver:read_manifest()
    H.check(manifest.session_id == runtime.session_id and manifest.heartbeat_unix_ms == 0,
        "normal shutdown did not publish the stopping heartbeat")
    local proof = read_json(runtime.store.retired_generation_path(runtime.session_id))
    H.check(proof and proof.session_id == runtime.session_id and proof.writes_stopped == true
        and proof.reason == "shutdown", "normal shutdown did not publish the canonical retirement proof")
    H.check(runtime.generation_retired({
        session_id = runtime.session_id, process_id = runtime.store.process_id,
        process_start = runtime.store.process_start,
        process_start_kind = runtime.store.process_start_kind,
    }), "runtime rejected its canonical native retirement proof")
    H.check(#driver.operations == 2, "normal shutdown issued an unexpected helper request count")
end)

H.case("new session manifest fences old bridge_replaced shutdown", function()
    local runtime = load_runtime("helper-takeover")
    local helper = attach_helper(runtime)
    local driver = helper_driver(runtime)
    local old_manifest = driver:read_manifest()
    H.check(old_manifest.session_id == runtime.session_id, "old manifest session mismatch")

    -- A replacement runtime publishes its session guard; then the replacement
    -- manifest reaches disk before the old runtime starts its shutdown. It
    -- shares the same fake REAPER host and spool, exactly like a reload.
    local replacement = assert(loadfile(H.bridge .. "mcp_reaper_runtime.lua"))(
        json, H.check, H.common(), spool .. "/helper-takeover", H.bridge)
    H.check(replacement.session_id ~= runtime.session_id, "replacement session was not new")
    H.check(replacement.generation_current() and not runtime.generation_current(),
        "replacement session guard did not supersede the old runtime")
    local replacement_value = {}
    for key, value in pairs(old_manifest) do replacement_value[key] = value end
    replacement_value.session_id = replacement.session_id
    replacement_value.heartbeat_unix_ms = os.time() * 1000
    write_json(driver.manifest_path, replacement_value)
    local replacement_bytes = driver:manifest_bytes()

    H.expect_error(function()
        runtime.dispatch("execute_lua_typed", {source = "return 1"})
    end, "generation was replaced", "stale native admission after takeover")
    H.expect_error(function()
        runtime.apply_edit_request({steps = json.array()}, nil, function() end)
    end, "generation was replaced", "stale edit admission after takeover")

    runtime.begin_shutdown("bridge_replaced")
    local status, passes = pump_shutdown(runtime, driver, 8)
    H.check(status == "error", "stale-generation shutdown was not rejected by the fence")
    H.check(passes <= 6, "stale-generation shutdown exceeded its bounded deferred passes")
    runtime.finish_shutdown()

    local state = runtime.shutdown_state
    H.check(not state.stopping_ack and not state.drain_ack and state.uncertain,
        "stale-generation shutdown falsely confirmed retirement")
    H.check(driver:manifest_bytes() == replacement_bytes,
        "old shutdown overwrote the replacement manifest bytes")
    H.check(read_json(driver.manifest_path).session_id == replacement.session_id,
        "old shutdown overwrote the replacement session")
    H.check(read_json(runtime.store.retired_generation_path(runtime.session_id)) == nil,
        "old shutdown published a canonical retirement proof without an ack")
    H.check(driver.writes == 0, "old shutdown mutated the manifest after takeover")
    H.check(#driver.operations <= 2, "old shutdown issued unbounded helper requests")
end)

H.case("already-exited old helper leaves takeover manifest and uncertainty", function()
    local runtime = load_runtime("helper-exited")
    local helper = attach_helper(runtime)
    local driver = helper_driver(runtime)
    local old_manifest = driver:read_manifest()

    local replacement = assert(loadfile(H.bridge .. "mcp_reaper_runtime.lua"))(
        json, H.check, H.common(), spool .. "/helper-exited", H.bridge)
    H.check(replacement.session_id ~= runtime.session_id, "replacement session was not new")
    local replacement_value = {}
    for key, value in pairs(old_manifest) do replacement_value[key] = value end
    replacement_value.session_id = replacement.session_id
    replacement_value.heartbeat_unix_ms = os.time() * 1000
    write_json(driver.manifest_path, replacement_value)
    local replacement_bytes = driver:manifest_bytes()

    -- Model a helper that exited before the old shutdown could address it:
    -- the request remains published but no response is ever written.
    driver.exited = true
    runtime.begin_shutdown("bridge_replaced")
    local status, passes = pump_shutdown(runtime, driver, 6)
    H.check(status == "bounded" and passes == 6,
        "already-exited helper shutdown did not stay bounded")
    runtime.finish_shutdown()

    local state = runtime.shutdown_state
    H.check(not state.stopping_ack and not state.drain_ack and state.uncertain,
        "already-exited helper falsely confirmed retirement")
    H.check(driver:manifest_bytes() == replacement_bytes,
        "already-exited old shutdown changed the replacement manifest")
    H.check(driver.writes == 0 and #driver.operations == 0,
        "already-exited helper processed or wrote stale generation state")
    H.check(read_json(runtime.store.retired_generation_path(runtime.session_id)) == nil,
        "already-exited helper produced a stale canonical retirement proof")
end)

H.finish("runtime-helper-takeover")
