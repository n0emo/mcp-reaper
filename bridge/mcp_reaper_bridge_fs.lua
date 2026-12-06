-- Lua peer for the native Windows bridge-fs v1 pinned slot protocol.
--
-- The helper is launched by the verified PowerShell supervisor outside the
-- REAPER callback. This module only publishes requests and consumes completed
-- responses; it never waits for the helper in a REAPER deferred callback.
--
-- Calls are queued FIFO behind a single in-flight slot exchange. A store or
-- scheduler coroutine may call `await`, which yields an explicit wait marker;
-- the deferred scheduler drives `step` outside that coroutine and resumes it
-- only after its ticket settles. Replies are matched by request ID and
-- sequence, so a heartbeat reply can never settle an unrelated ticket.
local json, check, context = ...
local bridge = {}
local magic = "MCPBFS1\n"
local header_bytes, request_capacity, response_capacity = 256, 2 * 1024 * 1024, 4 * 1024 * 1024
local request_slot, response_slot = "request.slot", "response.slot"
local max_tickets = 128
local default_timeout_ms, default_retries = 5000, 1
local crc_table = {}
for index = 0, 255 do
    local value = index
    for _ = 1, 8 do
        value = (value & 1) == 1 and (0xedb88320 ~ (value >> 1)) or (value >> 1)
    end
    crc_table[index] = value
end
local function crc32(value)
    local result = 0xffffffff
    for index = 1, #value do
        result = crc_table[(result ~ value:byte(index)) & 0xff] ~ (result >> 8)
    end
    return (result ~ 0xffffffff) & 0xffffffff
end

local function hex32(value)
    return type(value) == "string" and #value == 32 and not value:find("[^0-9a-f]")
end
local function digest(value)
    return type(value) == "string" and #value == 64 and not value:find("[^0-9a-f]")
end
local function path(...)
    return table.concat({...}, "\\")
end
local function read_file(filename, limit)
    local file = io.open(filename, "rb")
    if not file then return nil end
    local source = file:read((limit or 4096) + 1)
    file:close()
    if source and #source <= (limit or 4096) then return source end
end
local function read_json(filename, limit)
    local source = read_file(filename, limit)
    if not source then return nil end
    local ok, value = pcall(json.decode, source)
    if ok and json.is_object(value) then return value end
end
local function number(value)
    if type(value) == "number" then return value end
    if type(value) == "string" and value:match("^%d+$") then return tonumber(value) end
end
local function clock()
    if type(reaper) == "table" and type(reaper.time_precise) == "function" then
        return reaper.time_precise()
    end
    return os.clock()
end
local function now_ms()
    -- The native tick fence compares the Lua heartbeat against the durable
    -- Unix-millisecond manifest value, so this must be wall-clock time.
    return os.time() * 1000
end

local function header(sequence, body, kind, status, nonce, request_id)
    local encoded = magic
        .. string.pack("<I4I4I8I8I4I4", 1, header_bytes, sequence, #body, crc32(body), 0)
        .. string.pack("<BBI2I4", kind, status, 0, 0)
        .. nonce .. request_id .. string.rep("\0", 144)
    check(#encoded == header_bytes, "Invalid bridge-fs header size.")
    local checksum = crc32(encoded)
    return encoded:sub(1, 36) .. string.pack("<I4", checksum) .. encoded:sub(41)
end

local function decode_header(value)
    if type(value) ~= "string" or #value ~= header_bytes or value:sub(1, 8) ~= magic then return nil end
    local protocol, length, sequence, body_length, body_crc, header_crc =
        string.unpack("<I4I4I8I8I4I4", value, 9)
    if protocol ~= 1 or length ~= header_bytes then return nil end
    if crc32(value:sub(1, 36) .. string.rep("\0", 4) .. value:sub(41)) ~= header_crc then return nil end
    local kind, status = string.unpack("<BB", value, 41)
    return {
        sequence = sequence, body_length = body_length, body_crc = body_crc,
        kind = kind, status = status, nonce = value:sub(49, 80),
        request_id = value:sub(81, 112),
    }
end

local status_names = {[0] = "applied", [1] = "absent", [2] = "contested",
    [3] = "busy", [4] = "error", [5] = "draining"}
local uncertain_codes = {
    stale_generation = true, host_gone = true, draining = true, transport = true,
    timeout = true, helper_lost = true, slot_failure = true,
}

local function failure(code, message)
    return {code = code, message = message, uncertain = true}
end

function bridge.new(store, options)
    options = options or {}
    local self = {
        store = store, session_id = store.session_id, instance_id = store.instance_id,
        nonce = options.nonce, sequence = 0, tick_sequence = 0, last_tick_ack = nil,
        last_tick_error = nil, last_error = nil, last_settled = nil,
        queue = {}, inflight = nil, request_slot = nil, response_slot = nil, mailbox = nil,
        next_launch = 0, launch_count = 0, candidate_missing = false,
        force_enabled = options.enabled, request_timeout_ms = options.timeout_ms or default_timeout_ms,
        request_retries = options.retries ~= nil and options.retries or default_retries,
        max_tickets = options.max_tickets or max_tickets,
        pending_tick = nil, pending_status = nil, tick_requested_at = 0,
        drain_ticket = nil, drained = false,
    }
    function self:mailbox_path()
        return path(self.store.directory, "bridge-fs-v1", self.session_id)
    end
    function self:new_id()
        local id = context.new_id()
        check(hex32(id), "bridge-fs generated an invalid request ID.")
        return id
    end
    function self:enabled()
        if self.force_enabled ~= nil then return self.force_enabled == true end
        if self:attached() then return true end
        if self.candidate_missing then return false end
        return type(self.launch) == "function"
    end
    function self:degraded()
        return not self:enabled()
    end
    function self:mode()
        if self:attached() then return "fast" end
        if self:enabled() then return "starting" end
        return "degraded"
    end
    function self:attached()
        return self.request_slot ~= nil and self.response_slot ~= nil
    end
    function self:validate_ready(ready)
        if type(ready) ~= "table" then return false, "bridge-fs ready record is absent." end
        if not hex32(self.nonce) then
            return false, "bridge-fs attach requires the authenticated launch nonce."
        end
        if ready.schema ~= "mcp-reaper-bridge-fs-ready-v1" or ready.protocol ~= 1 then
            return false, "bridge-fs ready identity mismatch."
        end
        if ready.nonce ~= self.nonce or ready.instance_id ~= self.instance_id
            or ready.session_id ~= self.session_id then
            return false, "bridge-fs ready nonce/generation mismatch."
        end
        local host = ready.host
        if type(host) ~= "table"
            or number(host.process_id) ~= number(self.store.process_id)
            or tostring(host.creation_filetime or "") ~= tostring(self.store.process_start or "")
            or host.process_start_kind ~= "windows-creation-handle" then
            return false, "bridge-fs ready host tuple mismatch."
        end
        local generation = ready.build_generation
        if type(generation) ~= "table" or generation.version ~= self.store.bridge_version then
            return false, "bridge-fs ready build generation mismatch."
        end
        if generation.source ~= nil and generation.source ~= json.null
            and not json.is_object(generation.source) then
            return false, "bridge-fs ready build source is malformed."
        end
        if generation.bridge_manifest_sha256 ~= nil and generation.bridge_manifest_sha256 ~= json.null
            and not digest(generation.bridge_manifest_sha256) then
            return false, "bridge-fs ready bridge manifest digest is malformed."
        end
        local helper = ready.helper
        if type(helper) ~= "table" or not number(helper.process_id)
            or not number(helper.started_unix_ms) then
            return false, "bridge-fs ready helper identity is malformed."
        end
        local mailbox = ready.mailbox
        if type(mailbox) ~= "table"
            or mailbox.relative ~= ("instances/" .. self.instance_id .. "/bridge-fs-v1/" .. self.session_id)
            or mailbox.request ~= request_slot or mailbox.response ~= response_slot
            or mailbox.header_bytes ~= header_bytes
            or mailbox.request_capacity ~= request_capacity
            or mailbox.response_capacity ~= response_capacity then
            return false, "bridge-fs ready mailbox bounds mismatch."
        end
        local directory = self:mailbox_path()
        local request = io.open(path(directory, request_slot), "r+b")
        local response = io.open(path(directory, response_slot), "r+b")
        if not request or not response then
            if request then request:close() end
            if response then response:close() end
            return false, "bridge-fs slots are unavailable."
        end
        self.nonce = ready.nonce
        self.mailbox = directory
        self.request_slot, self.response_slot = request, response
        self.ready = ready
        -- The supervisor snapshot and generated script are no longer needed
        -- once the verified helper has published ready.
        os.remove(path(self.store.directory, "bridge-fs-helper.exec"))
        os.remove(path(self.store.directory, "bridge-fs-supervisor.ps1"))
        return true
    end
    function self:attach()
        if self:attached() then return true end
        local ready = read_json(path(self:mailbox_path(), "ready.json"), 65536)
        local valid, problem = self:validate_ready(ready)
        if not valid then
            self.last_error = problem
            return false
        end
        return true
    end
    function self:ensure()
        if self:attached() then return true end
        if self.candidate_missing then return false end
        if type(self.launch) ~= "function" then
            self.last_error = "No verified bridge-fs companion is configured."
            return false
        end
        local now = os.time()
        if now < (self.next_launch or 0) then
            -- Another deferred turn may find the asynchronously launched
            -- supervisor already ready. Attaching is a bounded file open and
            -- must not wait for the launch rate limit.
            return self:attach()
        end
        self.next_launch = now + 30
        -- The helper validates the bound instance manifest before every
        -- mutation and exits if the generation is absent or stale. Publish the
        -- one-time bootstrap manifest before the verified launch, not after a
        -- ready race.
        if type(self.store.heartbeat) == "function" then
            local published, problem = pcall(self.store.heartbeat, false)
            if not published or problem == false then
                self.last_error = "Could not publish the bootstrap instance manifest: "
                    .. tostring(problem)
                return false
            end
        end
        local ok, command, script = pcall(self.launch)
        if not ok then
            self.candidate_missing = true
            self.last_error = tostring(command)
            if script then os.remove(script) end
            return false
        end
        if command == nil then
            self.candidate_missing = true
            self.last_error = "No verified bridge-fs companion is installed or archived."
            if script then os.remove(script) end
            return false
        end
        if type(command) ~= "string" then
            self.last_error = "The bridge-fs supervisor command is invalid."
            return false
        end
        if type(reaper.ExecProcess) ~= "function" then
            self.candidate_missing = true
            self.last_error = "The REAPER host cannot start the bridge-fs supervisor."
            if script then os.remove(script) end
            return false
        end
        self.launch_count = self.launch_count + 1
        local launched = reaper.ExecProcess(command, -1)
        if launched == nil then
            self.candidate_missing = true
            self.last_error = "REAPER could not start the bridge-fs supervisor."
            if script then os.remove(script) end
            return false
        end
        return self:attach()
    end
    function self:close()
        self.closed = true
        local pending = {}
        if self.inflight then pending[#pending + 1] = self.inflight end
        for _, ticket in ipairs(self.queue) do pending[#pending + 1] = ticket end
        for _, ticket in ipairs(pending) do
            if not ticket.ready then
                self:transport_failure(ticket, "helper_lost",
                    "The bridge-fs mailbox closed before the request settled. "
                    .. "The operation may still have applied.")
            end
        end
        self.queue, self.inflight = {}, nil
        if self.request_slot then self.request_slot:close(); self.request_slot = nil end
        if self.response_slot then self.response_slot:close(); self.response_slot = nil end
    end
    function self:transport_failure(ticket, code, message)
        ticket.error = failure(code, message)
        ticket.ready = true
        if self.inflight == ticket then self.inflight = nil end
        for index = #self.queue, 1, -1 do
            if self.queue[index] == ticket then table.remove(self.queue, index) end
        end
        if ticket.op == "tick" then self.last_tick_error = ticket.error end
        self.last_settled = ticket
        return ticket
    end
    function self:settle(ticket, value)
        ticket.response = value
        ticket.ready = true
        ticket.settled_at = clock()
        self.inflight = nil
        self.last_settled = ticket
        local error_value = type(value) == "table" and value.error
        local code = type(error_value) == "table" and error_value.code or nil
        if code and uncertain_codes[code] then ticket.uncertain = code end
        if code == "stale_generation" or code == "host_gone"
            or (code == "draining" and ticket.op ~= "drain") then
            ticket.error = failure(code, error_value.message or "The bridge-fs generation is unavailable.")
        end
        if ticket.op == "tick" then
            if value.status == "applied" then
                self.last_tick_ack = value
                self.last_tick_error = nil
            else
                self.last_tick_error = error_value
            end
        elseif ticket.op == "drain" then
            if value.status == "draining" then self.drained = true end
        elseif ticket.op == "status" then
            self.last_status = value
        end
        return ticket
    end
    function self:read_response(ticket)
        if not self:attached() then
            return nil, failure("helper_lost", "The bridge-fs helper is not attached. The operation may have applied.")
        end
        self.response_slot:seek("set", 0)
        local first = self.response_slot:read(header_bytes)
        local decoded = decode_header(first)
        if not decoded or decoded.kind ~= 2 or decoded.sequence ~= ticket.sequence
            or decoded.request_id ~= ticket.request_id or decoded.nonce ~= self.nonce
            or decoded.body_length > response_capacity then
            return nil
        end
        self.response_slot:seek("set", header_bytes)
        local body = decoded.body_length > 0 and self.response_slot:read(decoded.body_length) or ""
        if type(body) ~= "string" or #body ~= decoded.body_length or crc32(body) ~= decoded.body_crc then
            return nil
        end
        self.response_slot:seek("set", 0)
        local stable = self.response_slot:read(header_bytes)
        if stable ~= first then return nil end
        local ok, value = pcall(json.decode, body)
        if not ok or not json.is_object(value) then return nil end
        if value.protocol ~= 1 or value.nonce ~= self.nonce or value.session_id ~= self.session_id
            or value.seq ~= ticket.sequence or value.request_id ~= ticket.request_id
            or value.status ~= status_names[decoded.status] then
            return nil
        end
        value.op = ticket.op
        return value
    end
    function self:publish(ticket)
        if not self:attached() then
            self:transport_failure(ticket, "helper_lost",
                "The bridge-fs helper is not attached. The operation may have applied.")
            return false
        end
        self.sequence = self.sequence + 1
        ticket.sequence = self.sequence
        local body = {
            protocol = 1, nonce = self.nonce, session_id = self.session_id,
            seq = ticket.sequence, request_id = ticket.request_id, op = ticket.op,
            generation = {
                instance_id = self.instance_id, session_id = self.session_id,
                host_pid = number(self.store.process_id),
                host_creation_filetime = tostring(self.store.process_start),
            },
        }
        for key, value in pairs(ticket.fields) do body[key] = value end
        local ok, encoded = pcall(json.encode, body)
        if not ok or type(encoded) ~= "string" then
            self:transport_failure(ticket, "slot_failure", "The bridge-fs request could not be encoded.")
            return false
        end
        if #encoded > request_capacity then
            self:transport_failure(ticket, "slot_failure", "The bridge-fs request exceeds its bound.")
            return false
        end
        local slot = self.request_slot
        slot:seek("set", header_bytes)
        local written = slot:write(encoded)
        if not written then
            self:transport_failure(ticket, "slot_failure", "Could not write the bridge-fs request body.")
            return false
        end
        slot:flush()
        slot:seek("set", 0)
        written = slot:write(header(ticket.sequence, encoded, 1, 0, self.nonce, ticket.request_id))
        if not written or not slot:flush() then
            self:transport_failure(ticket, "slot_failure", "Could not publish the bridge-fs request header.")
            return false
        end
        ticket.attempts = (ticket.attempts or 0) + 1
        ticket.deadline = clock() + (ticket.timeout_ms / 1000)
        self.inflight = ticket
        return true
    end
    function self:enqueue(operation, fields, options)
        options = options or {}
        check(type(operation) == "string" and operation:match("^[a-z_]+$"),
            "Invalid bridge-fs operation.")
        check(type(fields) == "table", "Invalid bridge-fs fields.")
        if not self:attached() then self:attach() end
        check(self:attached(), "The bridge-fs helper is not attached.")
        check(#self.queue + (self.inflight and 1 or 0) < self.max_tickets,
            "The bridge-fs request queue is full.")
        local ticket = {
            op = operation, fields = fields, client = self,
            request_id = options.request_id or self:new_id(),
            ready = false, response = nil, error = nil, uncertain = nil,
            attempts = 0, timeout_ms = options.timeout_ms or self.request_timeout_ms,
            retries = options.retries ~= nil and options.retries or self.request_retries,
            created_at = clock(),
        }
        check(hex32(ticket.request_id), "bridge-fs generated an invalid request ID.")
        self.queue[#self.queue + 1] = ticket
        return ticket
    end
    function self:step()
        if not self:attached() then
            if self:enabled() and not self.candidate_missing then self:attach() end
            if not self:attached() then return false end
        end
        local progressed = false
        if self.inflight then
            local ticket = self.inflight
            local value, transport = self:read_response(ticket)
            if value then
                self:settle(ticket, value)
                progressed = true
            elseif transport then
                self:transport_failure(ticket, transport.code, transport.message)
                progressed = true
            elseif clock() >= (ticket.deadline or 0) then
                if ticket.attempts <= ticket.retries then
                    progressed = self:publish(ticket) or progressed
                else
                    self:transport_failure(ticket, "timeout",
                        "The bridge-fs helper did not answer before its bounded timeout. "
                        .. "The operation may still have applied.")
                    progressed = true
                end
            end
        end
        if not self.inflight and #self.queue > 0 then
            local ticket = table.remove(self.queue, 1)
            progressed = self:publish(ticket) or progressed
        end
        return progressed
    end
    function self:await(operation, fields, options)
        check(coroutine.isyieldable(), "bridge-fs await is only available inside a coroutine.")
        if operation == "drain" and type(fields) == "table" and fields.reason == "bridge_replaced" then
            -- The native drain reason set is shutdown|reload. A replaced bridge
            -- is a shutdown drain whose retirement proof names bridge_replaced.
            local normalized = {}
            for key, value in pairs(fields) do normalized[key] = value end
            normalized.reason = "shutdown"
            if normalized.retire_generation_reason == nil then
                normalized.retire_generation_reason = "bridge_replaced"
            end
            fields = normalized
        end
        local ticket = self:enqueue(operation, fields, options)
        while not ticket.ready do
            coroutine.yield({__mcp_bridge_fs_wait_v1 = true, ticket = ticket})
        end
        if ticket.error then
            local message = type(ticket.error) == "table" and ticket.error.message
                or tostring(ticket.error)
            self.last_error = message
            error(message, 0)
        end
        return ticket.response, ticket
    end
    function self:cancel(ticket, code, message)
        if not ticket or ticket.ready then return false end
        self:transport_failure(ticket, code or "cancelled", message or "The bridge-fs request was cancelled.")
        return true
    end
    function self:consume_tick()
        local ticket = self.pending_tick
        if not ticket or not ticket.ready then return nil end
        self.pending_tick = nil
        if ticket.response then return ticket.response end
        return nil
    end
    function self:heartbeat(stopping, options)
        if not self:attached() then return false end
        options = options or {}
        if stopping then
            local ticket = self.pending_tick
            if ticket and not ticket.ready and ticket.fields.tick_unix_ms == 0 then return true end
            self.tick_sequence = self.tick_sequence + 1
            local ok, queued = pcall(self.enqueue, self, "tick", {
                tick_unix_ms = 0, tick_seq = self.tick_sequence,
            }, {timeout_ms = options.timeout_ms or 3000, retries = 0})
            if not ok then self.last_error = tostring(queued); return false end
            self.pending_tick = queued
            return true
        end
        local now = now_ms()
        local ticket = self.pending_tick
        if ticket and not ticket.ready then return true end
        if ticket and ticket.ready then self:consume_tick() end
        if not options.force and now - (self.tick_requested_at or 0) < 750 then return true end
        self.tick_requested_at = now
        self.tick_sequence = self.tick_sequence + 1
        local ok, queued = pcall(self.enqueue, self, "tick", {
            tick_unix_ms = now, tick_seq = self.tick_sequence,
        }, {timeout_ms = options.timeout_ms or 5000, retries = options.retries or 0})
        if not ok then self.last_error = tostring(queued); return false end
        self.pending_tick = queued
        return true
    end
    function self:tick()
        if not self:attached() then
            self:ensure()
            if not self:attached() then self:attach() end
            if not self:attached() then return nil end
        end
        self:step()
        self:heartbeat(false)
        self:step()
        return self:consume_tick()
    end
    function self:status()
        if not self:attached() then
            if self:enabled() then self:attach() end
            if not self:attached() then return nil end
        end
        self:step()
        local ticket = self.pending_status
        if ticket and ticket.ready then
            self.pending_status = nil
            return ticket.response
        end
        if not ticket then
            local ok, queued = pcall(self.enqueue, self, "status", {},
                {timeout_ms = 2000, retries = 0})
            if ok then self.pending_status = queued end
            self:step()
        end
        ticket = self.pending_status
        if ticket and ticket.ready then
            self.pending_status = nil
            return ticket.response
        end
        return nil
    end
    function self:drain(reason, options)
        if not self:attached() then return false end
        options = options or {}
        if self.drain_ticket and not self.drain_ticket.ready then return self.drain_ticket end
        local fields = {reason = reason or "shutdown"}
        if fields.reason == "bridge_replaced" then fields.reason = "shutdown" end
        if options.retire_generation_reason ~= nil then
            fields.retire_generation_reason = options.retire_generation_reason
        end
        local ok, queued = pcall(self.enqueue, self, "drain", fields,
            {timeout_ms = options.timeout_ms or 3000, retries = 0})
        if not ok then self.last_error = tostring(queued); return false end
        self.drain_ticket = queued
        return queued
    end
    function self:drain_wait(reason, seconds, options)
        if not self:attached() then return false end
        local ticket = self.drain_ticket
        if not ticket or ticket.ready then
            options = options or {}
            if options.retire_generation_reason == nil
                and (reason == "shutdown" or reason == "bridge_replaced") then
                options.retire_generation_reason = reason
            end
            local helper_reason = reason == "bridge_replaced" and "shutdown" or reason
            ticket = self:drain(helper_reason, options)
            if not ticket then return false end
        end
        local deadline = clock() + (seconds or 2)
        while not ticket.ready and clock() <= deadline do self:step() end
        if not ticket.ready then
            self:transport_failure(ticket, "timeout",
                "The bridge-fs drain did not complete before its bounded deadline.")
        end
        if ticket.error then return false end
        local response = ticket.response
        if response and response.status == "draining" then
            self.drained = true
            self:close()
            return true
        end
        return false
    end
    function self:poll()
        local previous = self.last_settled
        self:step()
        if self.last_settled and self.last_settled ~= previous then
            return self.last_settled.response
        end
    end
    return self
end

function bridge.command(store, source_directory, options)
    check(store.windows, "bridge-fs is only available on Windows.")
    options = options or {}
    if type(store.heartbeat) == "function" then
        local ok, published = pcall(store.heartbeat, false)
        check(ok and published ~= false,
            "Could not publish the bootstrap instance manifest before launching bridge-fs.")
    end
    local win = store.windows
    local architecture = (os.getenv("PROCESSOR_ARCHITECTURE") or ""):upper()
    local target = architecture == "ARM64" and "aarch64-pc-windows-msvc"
        or architecture == "AMD64" and "x86_64-pc-windows-msvc" or nil
    check(target, "The bridge-fs host architecture is unsupported.")
    check(type(options.nonce) == "string" and #options.nonce == 32,
        "The bridge-fs launch nonce is missing.")
    check(type(store.process_id) == "string" and store.process_id:match("^%d+$"),
        "The bridge-fs host process identity is unavailable.")
    check(type(store.process_start) == "string" and store.process_start:match("^%d+$"),
        "The bridge-fs host creation identity is unavailable.")
    local program = assert(loadfile(source_directory .. "mcp_reaper_windows_worker.lua"))()
    local machine = target:find("aarch64", 1, true) and 43620 or 34404
    local script = "$ErrorActionPreference='Stop'\n"
        .. "$Operation='bridge-fs'\n"
        .. "$BridgeInput=" .. win.literal(store.root) .. "\n"
        .. "$BridgeFsInstance=" .. win.literal(store.instance_id) .. "\n"
        .. "$BridgeFsSession=" .. win.literal(store.session_id) .. "\n"
        .. "$BridgeFsPid=" .. win.literal(store.process_id) .. "\n"
        .. "$BridgeFsStart=" .. win.literal(store.process_start) .. "\n"
        .. "$BridgeFsNonce=" .. win.literal(options.nonce) .. "\n"
        .. "$SourceInput=" .. win.literal(source_directory) .. "\n"
        .. "$ResourceInput=" .. win.literal(options.resource or "") .. "\n"
        .. "$Version=" .. win.literal(store.bridge_version) .. "\n"
        .. "$Protocol=" .. tostring(store.artifact_worker_protocol or 1) .. "\n"
        .. "$Target=" .. win.literal(target) .. "\n"
        .. "$Machine=" .. tostring(machine) .. "\n"
        .. win.files .. program
    local path = path(store.directory, "bridge-fs-supervisor.ps1")
    -- The parent instance directory already carries the protected strict DACL;
    -- this one-time generated supervisor inherits it and is deleted after ready.
    os.remove(path)
    local file, failure = io.open(path, "wb")
    check(file, failure or "Could not publish the bridge-fs supervisor.")
    check(file:write(script) and file:close(), "Could not finish the bridge-fs supervisor.")
    return win.command(path, script), path
end

function bridge.available(store, nonce)
    local ready = read_json(path(store.directory, "bridge-fs-v1", store.session_id, "ready.json"), 65536)
    if not ready then return false end
    if nonce ~= nil and ready.nonce ~= nonce then return false end
    return true
end

function bridge.crc32(value) return crc32(value) end
bridge.HEADER_BYTES = header_bytes
bridge.REQUEST_CAPACITY = request_capacity
bridge.RESPONSE_CAPACITY = response_capacity
return bridge
