-- Linux-only companion to the real queue test. All paths are fixture-owned.
local root, disk, public, instance, session, scratch = ...
if arg[1] == "exit-without-shutdown" then
    root, disk, public, instance, session, scratch = table.unpack(arg, 2)
end
local json = dofile(root .. "/bridge/mcp_reaper_json.lua")
local function make(id)
    return assert(loadfile(root .. "/bridge/mcp_reaper_runtime_store.lua"))(
        json, assert, disk, instance, id)
end
reaper = {GetAppVersion = function() return "fixture" end}
local directory = disk .. "/instances/" .. instance
local manifest = directory .. ".json"
local function read()
    local file = assert(io.open(manifest, "rb"))
    local bytes = file:read("*a")
    assert(file:close())
    return json.decode(bytes), bytes
end
local function exists(name)
    local f = io.open(name, "rb")
    if not f then return false end
    f:close()
    return true
end
local function eventually(test)
    for _ = 1, 100 do
        if test() then return end
        assert(os.execute("sleep 0.03"))
    end
    error("heartbeat mirror did not settle")
end
local function quote(s) return "'" .. s:gsub("'", "'\\''") .. "'" end
local function start(id)
    local s = make(id)
    assert(s.open_request_queue())
    assert(s.heartbeat(false))
    assert(read().session_id == id and read().request_queue_dev)
    return s
end
if arg[1] == "exit-without-shutdown" then
    local s = start(session)
    if scratch then
        local pending = assert(io.open(public .. "/pending.req", "wb"))
        assert(pending:write("pending") and pending:close())
        assert(os.rename(public, scratch .. "/displaced"))
        assert(s.exclusive_directory(public))
        assert(s.exclusive_directory(public .. "/.active"))
        assert(not s.request_queue_current())
        assert(s.heartbeat(false))
        eventually(function()
            local m = read()
            return m.request_transport and not m.request_queue_dev and not m.request_queue_ino
        end)
    end
    os.exit(0, false)
end

local a = start(session)
local first = read().heartbeat_unix_ms
local old = assert(io.open(manifest, "rb"))
local clock = os.time
local function tick(offset)
    local seconds = clock() + offset
    os.time = function() return seconds end
    local ok, sequence = a.heartbeat(false)
    os.time = clock
    assert(ok)
    return seconds * 1000, assert(sequence)
end
-- Hold the real writer lock across several polls. The callback must
-- return while the lock is held, and the newest observed stamp wins.
local lock = assert(io.popen("exec /usr/bin/perl -MFcntl=:flock -e " .. quote([[
    open(my $d, "<", $ARGV[0]) or die;
    flock($d, LOCK_EX) or die;
    $| = 1; print "held\n"; sleep 1;
]]) .. " -- " .. quote(directory)))
assert(lock:read("*l") == "held")
tick(1)
assert(os.execute("sleep 0.15"))
local latest, sequence = tick(2)
assert(not a.last_mirrored_heartbeat())
os.time = function() return first // 1000 + 10 end
assert(not a.publisher_available())
os.time = clock
assert(read().heartbeat_unix_ms == first)
assert(lock:close())
eventually(function() return read().heartbeat_unix_ms == latest and a.last_mirrored_heartbeat() == sequence end)
assert(a.publisher_available())
assert(json.decode(old:read("*a")).heartbeat_unix_ms == first)
assert(old:close())
tick(-11)
assert(os.execute("sleep 0.15"))
assert(read().heartbeat_unix_ms == latest)
tick(10)
assert(os.execute("sleep 0.15"))
assert(read().heartbeat_unix_ms == latest)
assert(a.last_mirrored_heartbeat() == sequence)

-- A reload has the same host PID and process start. Even a late tick
-- followed by a late stop cannot replace the successor's manifest.
local other = (session:sub(1, 1) == "a" and "b" or "a") .. session:sub(2)
local b = start(other)
local _, claimed = read()
tick(3)
assert(os.execute("sleep 0.15"))
assert(a.heartbeat(true))
a.close_request_queue()
local _, after = read()
assert(after == claimed and not exists(public))
assert(b.heartbeat(true))
b.close_request_queue()
assert(read().heartbeat_unix_ms == 0 and not read().request_transport)
assert(not b.heartbeat(false))

-- A successor unable to create its own tmpfs queue also fences the
-- previous mirror. Force that fallback with a pre-existing directory.
a = start(session)
local blocked = public:gsub("%-" .. session .. "%-", "-" .. other .. "-", 1)
assert(a.exclusive_directory(blocked))
local disk_only = make(other)
assert(not disk_only.open_request_queue())
assert(disk_only.heartbeat(false))
local m, registered = read()
assert(m.session_id == other and not m.request_transport)
tick(2)
assert(os.execute("sleep 0.15"))
assert(a.heartbeat(true))
a.close_request_queue()
assert(select(2, read()) == registered)
assert(disk_only.heartbeat(true))
assert(read().heartbeat_unix_ms == 0)
assert(os.remove(blocked))

-- Exit a separate offline Lua host without Lua finalizers or an atexit
-- callback. Its child must retire only its own marker and empty queue.
local args = {arg[-1], root .. "/tests/fixtures/transport-heartbeat.lua",
    "exit-without-shutdown", root, disk, public, instance, session}
for i, v in ipairs(args) do args[i] = quote(v) end
assert(os.execute(table.concat(args, " ")))
eventually(function() return not exists(public) and read().heartbeat_unix_ms == 0 end)
args[#args + 1] = quote(scratch)
assert(os.execute(table.concat(args, " ")))
eventually(function()
    return not exists(scratch .. "/displaced/.active") and read().heartbeat_unix_ms == 0
end)
assert(exists(scratch .. "/displaced/pending.req"))
assert(exists(public .. "/.active"))
assert(os.rename(public, scratch .. "/decoy"))

-- Change only the isolated store's embedded Perl, never the installed
-- bridge, host filesystem capacity, or another process.
local function upvalue(fn, key)
    for i = 1, 100 do
        local name, value = debug.getupvalue(fn, i)
        if name == key then return value, i end
    end
    error("missing " .. key)
end
local function inject(pattern, replacement)
    local s = make(session)
    local pump = upvalue(s.heartbeat, "pump_heartbeat")
    local source, index = upvalue(pump, "linux_mirror")
    local changed, n = source:gsub(pattern, function() return replacement end, 1)
    assert(n == 1, pattern)
    debug.setupvalue(pump, index, changed)
    assert(s.open_request_queue())
    return s
end

-- ENOSPC on first tick write or a failed bootstrap removes the private
-- mailbox and hands off only after an explicit unpublished response.
for _, point in ipairs({
    {"syswrite%(%$tick, %$guard%) == 32", "0"},
    {'syswrite%(%$capture, %$guard %. "%-"%) == 33', "0"},
    {"%$progress_pid = fork%(%);", "$progress_pid = undef;"},
    {'syswrite%(%$ready_write, "1"%) == 1', "0"},
    {"syswrite%(%$out, %$bytes%) == length%(%$bytes%)", "0"},
}) do
    local s = inject(table.unpack(point))
    assert(s.heartbeat(false))
    assert(not exists(public) and not s.request_queue_current())
    assert(not read().request_transport and s.heartbeat(false))
    assert(s.heartbeat(true) and read().heartbeat_unix_ms == 0)
    s.close_request_queue()
end

-- Unknown ownership is never an acknowledgement. Inject failures only
-- when examining the manifest, leaving verification of the private queue
-- and the initial staging file intact.
for _, fault in ipairs({
    {"my @a = stat%(%$handle%);", [[my @a = $name eq $manifest ? () : stat($handle);]]},
    {"my @b = lstat%(%$name%);", [[my @b = $name eq $manifest ? () : lstat($name);]]},
    {"my %$stop = publish%(%$stopped, 0%);", [[my $stop = "skipped";]]},
    {"my %$stop = publish%(%$stopped, 0%);", [[my $stop; exit 0;]]},
}) do
    local s = inject(table.unpack(fault))
    assert(s.heartbeat(false))
    local _, before = read()
    assert(not s.heartbeat(true) and not s.publisher_drained())
    assert(not s.retire_generation("shutdown") and not s.close_request_queue())
    assert(select(2, read()) == before and not exists(public))
end

-- A different inode alone cannot prove takeover. Check both publishers.
for _, synced in ipairs({false, true}) do
    local s = make(session)
    if synced then s.set_private_sync(function() return true end) end
    s.open_request_queue()
    assert(s.heartbeat(false))
    local replacement = manifest .. ".invalid"
    local file = assert(io.open(replacement, "wb"))
    assert(file:write("{}") and file:close())
    assert(os.execute("chmod 600 " .. quote(replacement)))
    assert(os.rename(replacement, manifest))
    assert(not s.heartbeat(true) and not s.publisher_drained())
    assert(not s.retire_generation("shutdown") and not exists(public))
    assert(select(2, read()) == "{}")
end

-- The original observation may complete while a newer one waits. If every
-- staged frame were discarded, a 1.2 s disk would starve a 1 Hz producer.
a = inject("my %$result = \"skipped\";", [[
    my $result = "skipped";
    if ($sample) { select undef, undef, undef, 1.2; }
]])
assert(a.heartbeat(false))
local observed, seq = tick(-2)
assert(os.execute("sleep 1"))
local newer, seq2 = tick(0)
eventually(function() return a.last_mirrored_heartbeat() == seq end)
assert(read().heartbeat_unix_ms == observed)
eventually(function() return a.last_mirrored_heartbeat() == seq2 end)
assert(read().heartbeat_unix_ms == newer)
assert(a.heartbeat(true))
a.close_request_queue()

-- After registration a dead publisher must never silently acknowledge
-- writes to an unlinked file or reacquire the manifest via fallback.
for _, fault in ipairs({
    {"my %$result = \"skipped\";", 'my $result = "skipped"; $ok = 0 if $sample;'},
    {"capture_progress%(%) unless %$ending;", "select undef, undef, undef, 0.2; exit 1;"},
}) do
    local s = inject(table.unpack(fault))
    assert(s.heartbeat(false))
    local _, before = read()
    if fault[1]:match("skipped") then assert(s.heartbeat(false)) end
    eventually(function() return not exists(public) end)
    assert(not s.heartbeat(false) and not s.heartbeat(false))
    assert(not s.heartbeat(true) and not s.publisher_drained())
    assert(not s.retire_generation("shutdown") and not s.close_request_queue())
    assert(select(2, read()) == before)
end

-- Lua sync callbacks are either honored before the locked commit or
-- rejected before changing the advertised durability.
a = start(session)
assert(not pcall(a.set_private_sync, function() return false end))
assert(a.durability == "atomic_unsynced")
local sync = make(other)
local allow, calls = false, 0
assert(sync.set_private_sync(function(stage)
    assert(exists(stage))
    calls = calls + 1
    return allow
end) == "atomic_synced")
assert(not sync.open_request_queue())
assert(not sync.heartbeat(false) and read().session_id == session)
allow = true
assert(sync.heartbeat(false) and read().session_id == other)
tick(1)
assert(a.heartbeat(true))
a.close_request_queue()
assert(read().session_id == other and read().heartbeat_unix_ms > 0)
allow = false
assert(not sync.heartbeat(true) and read().heartbeat_unix_ms > 0)
allow = true
assert(sync.heartbeat(true) and read().heartbeat_unix_ms == 0 and calls == 4)
print("PASS heartbeat lifecycle, delayed publication and sync fencing")
