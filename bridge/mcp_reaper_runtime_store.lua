local json, check, root, instance_id, session_id, existing = ...
local store = {}
local separator = package.config:sub(1, 1)
local windows = separator == "\\"
local max_record_bytes = 2 * 1024 * 1024

local function path_join(parent, name)
    return parent .. separator .. name
end

local function quote(path)
    return "'" .. path:gsub("'", "'\\''") .. "'"
end

local function private_directory(path)
    if windows then
        reaper.RecursiveCreateDirectory(path, 0)
        return
    end
    local quoted = quote(path)
    -- Do not chmod a pre-existing, potentially shared location chosen by the user.
    local permitted = " -prune -type d ! -perm -0040 ! -perm -0020 ! -perm -0010"
        .. " ! -perm -0004 ! -perm -0002 ! -perm -0001 -print"
    check(os.execute("umask 077; mkdir -p -- " .. quoted
        .. " && test -n \"$(find " .. quoted .. permitted .. ")\""),
        "The bridge spool must be a private directory: " .. path)
end

if not (windows and (root:match("^%a:[/\\]") or root:match("^[/\\][/\\]")) or not windows and root:sub(1, 1) == "/") then
    local shell = io.popen(windows and "cd" or "pwd -P", "r")
    check(shell, "Use an absolute MCP_REAPER_BRIDGE_DIR.")
    local current = shell:read("*l")
    shell:close()
    check(current and current ~= "", "Use an absolute MCP_REAPER_BRIDGE_DIR.")
    root = path_join(current, root)
end

local instances = path_join(root, "instances")
local directory = path_join(instances, instance_id)
local jobs_directory = path_join(directory, "jobs")
if not existing then
    private_directory(root)
    private_directory(instances)
    private_directory(directory)
    private_directory(jobs_directory)
end
store.directory = directory
store.root = root
store.instances_directory = instances
store.bridge_version = "0.1.5"

local function is_id(value)
    return type(value) == "string" and #value == 32 and not value:find("[^0-9a-f]")
end

local function job_owner(id)
    if type(id) ~= "string" or #id ~= 65 then return end
    local owner, key = id:match("^([0-9a-f]+)%-([0-9a-f]+)$")
    if is_id(owner) and is_id(key) then return owner end
end

local function manifest_path(owner)
    return path_join(instances, owner .. ".json")
end

local function job_path(owner, id)
    return path_join(path_join(path_join(instances, owner), "jobs"), id .. ".json")
end

local function read_bytes(path, limit)
    limit = limit or max_record_bytes
    local file = io.open(path, "rb")
    if not file then return end
    local bytes = limit + 1
    if limit > max_record_bytes then
        local size = file:seek("end")
        if not size or size > limit or not file:seek("set") then file:close(); return end
        bytes = size + 1
    end
    local source = file:read(bytes)
    file:close()
    if source and #source <= limit then return source end
end

local function read(path, limit)
    local source = read_bytes(path, limit)
    if source then
        local ok, value = pcall(json.decode, source)
        if ok and json.is_object(value) then return value end
    end
end

local function publish_bytes(path, source, limit)
    if #source > (limit or max_record_bytes) then return false end
    local temporary = path .. "." .. session_id .. ".tmp"
    local file = io.open(temporary, "wb")
    if not file then return false end
    local written = file:write(source)
    local closed = file:close()
    if written and closed then
        if os.rename(temporary, path) then return true end
        if windows then
            -- The Windows C runtime cannot rename over an existing entry.
            local previous = path .. ".previous"
            os.remove(previous)
            if os.rename(path, previous) then
                if os.rename(temporary, path) then
                    os.remove(previous)
                    return true
                end
                os.rename(previous, path)
            end
        end
    end
    os.remove(temporary)
    return false
end

local function publish(path, value, limit)
    return publish_bytes(path, json.encode(value), limit)
end

local function read_current(path, limit)
    return read(path, limit) or (windows and read(path .. ".previous", limit) or nil)
end

local function linux_process(path)
    local file = io.open(path, "rb")
    if not file then return end
    local stat = file:read("*l")
    file:close()
    if not stat then return end
    local pid, remaining = stat:match("^(%d+) %(.+%) (.+)$")
    if not remaining then return end
    local index = 3
    for field in remaining:gmatch("[^ ]+") do
        if index == 22 then return pid, field end
        index = index + 1
    end
end

local pid, process_start = linux_process("/proc/self/stat")

function store.process_alive(manifest)
    if not manifest or not pid or type(manifest.process_id) ~= "string"
        or not manifest.process_id:match("^%d+$") or type(manifest.process_start) ~= "string" then return end
    local _, started = linux_process("/proc/" .. manifest.process_id .. "/stat")
    return started == manifest.process_start
end

function store.manifest(owner)
    return read_current(manifest_path(owner))
end

function store.heartbeat(stopping)
    if stopping then
        local current = read_current(manifest_path(instance_id))
        if not current or current.session_id ~= session_id then return true end
    end
    return publish(manifest_path(instance_id), {
        instance_id = instance_id, session_id = session_id, spool_directory = directory,
        heartbeat_unix_ms = stopping and 0 or os.time() * 1000, reaper_version = reaper.GetAppVersion(),
        bridge_version = store.bridge_version, process_id = pid, process_start = process_start,
    })
end

local terminal = {completed = true, failed = true, cancelled = true, expired = true, lost = true}
store.terminal = terminal
local active = {queued = true, running = true, cancelling = true}

function store.read_job(id)
    local owner = job_owner(id)
    check(owner, "Invalid Lua job ID.")
    local record = read_current(job_path(owner, id))
    if not record or record.instance_id ~= owner or record.job_id ~= id or not is_id(record.session_id)
        or not is_id(record.project_id) or not (terminal[record.state] or active[record.state])
        or type(record.log) ~= "string" or type(record.log_truncated) ~= "boolean"
        or type(record.created_unix_ms) ~= "number" or record.wire_version ~= 1 then return end
    if not terminal[record.state] then
        local manifest = store.manifest(owner)
        local process_gone = store.process_alive(manifest) == false
        if manifest and (manifest.session_id ~= record.session_id or manifest.heartbeat_unix_ms == 0 or process_gone) then
            record.state, record.error = "lost", "The bridge session ended before this job recorded a terminal outcome."
        elseif not manifest or type(manifest.heartbeat_unix_ms) ~= "number"
            or os.time() * 1000 - manifest.heartbeat_unix_ms >= 10000 then
            record.state, record.error = "unreachable", "The originating bridge stopped responding. Native work may still be running."
        end
    end
    return record
end

function store.write_job(record)
    return publish(job_path(instance_id, record.job_id), record)
end

function store.remove_job(id)
    local owner = job_owner(id)
    check(owner, "Invalid Lua job ID.")
    return os.remove(job_path(owner, id))
end

local function enumerate(directory_name, enumerate_name, visitor)
    enumerate_name(directory_name, -1)
    local index = 0
    while true do
        local filename = enumerate_name(directory_name, index)
        if not filename then break end
        visitor(filename)
        index = index + 1
    end
end

local function latest_first(a, b)
    if a.created_unix_ms == b.created_unix_ms then return a.job_id > b.job_id end
    return a.created_unix_ms > b.created_unix_ms
end

function store.jobs(local_only, limit, project_id)
    local records = {}
    local function collect(owner)
        if not is_id(owner) then return end
        local path = path_join(path_join(instances, owner), "jobs")
        enumerate(path, reaper.EnumerateFiles, function(filename)
            local id = filename:match("^([0-9a-f%-]+)%.json$")
            if id and job_owner(id) == owner then
                local record = store.read_job(id)
                if record and (not project_id or record.project_id == project_id) then
                    records[#records + 1] = record
                    if limit and #records >= limit * 2 then
                        table.sort(records, latest_first)
                        for index = #records, limit + 1, -1 do records[index] = nil end
                    end
                end
            end
        end)
    end
    if local_only then
        collect(instance_id)
    else
        enumerate(instances, reaper.EnumerateSubdirectories, collect)
    end
    table.sort(records, latest_first)
    if limit then
        for index = #records, limit + 1, -1 do records[index] = nil end
    end
    return records
end

store.private_directory = private_directory
store.read_record, store.publish_record = read_current, publish
store.read_bytes, store.publish_bytes = read_bytes, publish_bytes
store.enumerate = enumerate
return store
