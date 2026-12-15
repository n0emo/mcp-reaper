local json, check, root, instance_id, session_id, existing = ...
local store = {}
local separator = package.config:sub(1, 1)
local windows = separator == "\\"
local max_record_bytes = 2 * 1024 * 1024
local win
local windows_cleanup
local fast_client, fast_inventory, fast_read_private_bytes, fast_ensure_directory
local fast_suspend = false
local startup_trace_path = os.getenv("MCP_REAPER_STARTUP_TRACE")
if startup_trace_path and startup_trace_path ~= "" then
    local trace_start = (type(reaper) == "table" and type(reaper.time_precise) == "function")
        and reaper.time_precise() or os.clock()
    local events = {}
    store._trace_events = events
    store._trace_event = function(event, detail)
        if #events >= 64 then return end
        local now = (type(reaper) == "table" and type(reaper.time_precise) == "function")
            and reaper.time_precise() or os.clock()
        events[#events + 1] = {
            event = event,
            elapsed_us = math.max(0, math.floor((now - trace_start) * 1e6 + 0.5)),
            detail = detail,
        }
    end
end
if windows then
    local directory = assert(debug.getinfo(1, "S").source:match("^@(.*[/\\])"))
    win = dofile(directory .. "mcp_reaper_windows.lua")
    windows_cleanup = dofile(directory .. "mcp_reaper_windows_cleanup.lua")
    store.windows = win
end

local function path_join(parent, name)
    if parent:sub(-1) == separator then return parent .. name end
    return parent .. separator .. name
end

local function quote(path)
    return "'" .. path:gsub("'", "'\\''") .. "'"
end

-- PowerShell is already required for private record metadata and Windows
-- worker setup. Encode scripts as base64 so paths never pass through a command
-- line parser.
local function powershell_script(script)
    local pipe = win.capture(script)
    if not pipe then return nil, false end
    local value = pipe:read("*a")
    local ok, _, code = pipe:close()
    return value, ok == true or code == 0
end

local function private_file(path)
    if windows then return true end
    -- BSD/macOS chmod does not accept GNU's `--` option terminator.
    local ok = os.execute("chmod 600 " .. quote(path) .. " 2>/dev/null")
    return ok == true or ok == 0
end

-- Create the private temporary file with mode 0600 before any content is
-- written, rather than relying on a post-write chmod.
local function private_create(path)
    if windows then
        -- Create the file with its own protected current-user/SYSTEM DACL at
        -- creation. This small script avoids parsing the large C# helper for
        -- every journal publication while preserving the strict child ACL.
        return win.run("$path=" .. win.literal(path) .. "\n" .. [=[
$ErrorActionPreference='Stop'
$user=[Security.Principal.WindowsIdentity]::GetCurrent().User
$acl=New-Object System.Security.AccessControl.FileSecurity
$acl.SetOwner($user)
$acl.SetAccessRuleProtection($true,$false)
foreach ($sid in @($user,(New-Object Security.Principal.SecurityIdentifier('S-1-5-18')))) {
  $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid,'FullControl','Allow')))
}
$file=New-Object IO.FileStream($path,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None,4096,[IO.FileOptions]::None,$acl)
$file.Dispose()
]=])
    end
    local ok = os.execute("umask 077; : 2>/dev/null > " .. quote(path))
    return ok == true or ok == 0
end

local function windows_directory(path, exclusive)
    if type(reaper) == "table" and type(reaper.MCPReaper_EnsurePrivateDir) == "function" then
        local ok, reason = reaper.MCPReaper_EnsurePrivateDir(path, root, exclusive == true)
        if ok == true then return true end
        return false, (type(reason) == "string" and reason ~= "") and reason
            or "the native Windows directory helper failed"
    end
    -- One-time bootstrap check/creation of the private spool directory.
    -- Steady-state verified fast-mode operations do not shell out.
    local script = "$ErrorActionPreference='Stop'\ntry {\n"
        .. win.files .. "\n"
        .. "$files = New-Object McpWindowsFiles\n"
        .. "try {\n"
        .. "  $null = $files.EnsurePrivateDirectory(" .. win.literal(path) .. ","
        .. win.literal(root) .. ",$" .. tostring(exclusive == true) .. ")\n"
        .. "  [Console]::WriteLine('ok')\n"
        .. "} finally { $files.Dispose() }\n"
        .. "} catch {\n"
        .. "  [Console]::WriteLine('error:' + $_.Exception.Message)\n"
        .. "  exit 1\n"
        .. "}"
    local pipe, start_err = win.capture(script)
    if not pipe then
        return false, "the Windows metadata helper could not start: " .. tostring(start_err or "unknown")
    end
    local output = pipe:read("*a") or ""
    local ok, _, code = pipe:close()
    if (ok == true or code == 0) and output:match("^ok%s*$") then
        return true
    end
    local detail = output:match("error:([^\r\n]+)") or output:match("([^\r\n]+)")
    if detail and detail ~= "" then
        return false, detail
    end
    return false, "the Windows metadata helper failed (exit " .. tostring(code or ok) .. ")"
end

local function private_directory(path, owner)
    if fast_client and fast_client() then
        check(fast_ensure_directory(path, "ensure", owner),
            "The bridge spool directory is not a supported native fast-mode destination: "
            .. tostring(store.last_fast_error or path))
        return
    end
    if windows then
        local ok, reason = windows_directory(path, false)
        check(ok, "The bridge spool must be a private directory: " .. path
            .. (reason and (": " .. reason) or ""))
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

function store.exclusive_directory(path, owner)
    if fast_client and fast_client() then
        return fast_ensure_directory(path, "create_new", owner)
    end
    if windows then
        local ok = windows_directory(path, true)
        return ok
    end
    local status = os.execute("umask 077; /bin/mkdir -- " .. quote(path) .. " 2>/dev/null")
    return status == true or status == 0
end

if not (windows and (root:match("^%a:[/\\]") or root:match("^[/\\][/\\]")) or not windows and root:sub(1, 1) == "/") then
    local shell = windows and win.capture("[Console]::Write((Get-Location).Path)") or nil
    if not windows then shell = io.popen("pwd -P", "r") end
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
    if not windows then
        private_directory(root)
        private_directory(instances)
        private_directory(directory)
    end
    private_directory(jobs_directory)
end
store.directory = directory
store.root = root
store.instances_directory = instances
store.instance_id = instance_id
store.session_id = session_id
store.artifacts_directory = path_join(directory, "artifacts-v1")
private_directory(store.artifacts_directory)
if store._trace_event then store._trace_event("store_dirs_done") end
store.artifact_workers_directory = path_join(directory, "artifact-workers-v1")
store.retired_generations_directory = path_join(directory, "retired-generations-v1")
store.bridge_version = "0.2.4"
store.artifact_worker_protocol = 1
-- Atomic visibility only by default. A trusted parent may install a private-file
-- sync callback; this is never reachable from MCP input.
local private_sync, linux_pump
store.durability = "atomic_unsynced"
store.durability_mode = store.durability
function store.set_private_sync(callback)
    check(callback == nil or type(callback) == "function", "Private sync must be a trusted function or nil.")
    check(not linux_pump or not linux_pump.mirror or callback == private_sync,
        "Reload the bridge before changing private sync on a Linux mirror.")
    private_sync = callback
    store.durability = callback and "atomic_synced" or "atomic_unsynced"
    store.durability_mode = store.durability
    return store.durability
end

local function is_id(value)
    return type(value) == "string" and #value == 32 and not value:find("[^0-9a-f]")
end

local function is_artifact_id(value)
    return type(value) == "string" and #value == 37 and value:sub(1, 5) == "art1_"
        and not value:sub(6):find("[^0-9a-f]")
end

local function is_writer_id(value)
    return type(value) == "string" and #value == 40 and value:sub(1, 8) == "writer1_"
        and not value:sub(9):find("[^0-9a-f]")
end

store.is_id, store.is_artifact_id, store.is_writer_id = is_id, is_artifact_id, is_writer_id
store.private_file = private_file
store.request_retention_ms = 24 * 60 * 60 * 1000

local artifact_directory, read_current

local function valid_artifact_producer(value)
    if value == nil then return true end
    if not json.is_object(value) or value.version ~= 1
        or (value.kind ~= "export" and value.kind ~= "binary")
        or not json.is_array(value.artifact_ids) or #value.artifact_ids < 1
        or #value.artifact_ids > 16 then return false end
    local seen = {}
    for _, id in ipairs(value.artifact_ids) do
        if not is_artifact_id(id) or seen[id] then return false end
        seen[id] = true
    end
    return true
end

local function owner_matches(owner, record)
    return type(owner) == "table"
        and owner.instance_id == record.instance_id and owner.session_id == record.session_id
        and owner.project_id == record.project_id and owner.job_id == record.job_id
end

local function job_sidecar_path(record)
    return path_join(path_join(directory, "jobs"), record.job_id .. ".mcp-artifact.json")
end
store.job_sidecar_path = job_sidecar_path

local function sidecar_ids(value)
    local ids, count = {}, 0
    local function add(descriptor)
        if not json.is_object(descriptor) or not is_artifact_id(descriptor.artifact_id) then return false end
        count = count + 1
        ids[descriptor.artifact_id] = true
        return true
    end
    if value.artifact ~= nil and not add(value.artifact) then return nil end
    if value.artifacts ~= nil then
        if not json.is_array(value.artifacts) then return nil end
        for _, descriptor in ipairs(value.artifacts) do
            if not add(descriptor) then return nil end
        end
    end
    return ids, count
end

local function valid_job_sidecar(value, record)
    if not json.is_object(value) then return false end
    if value.version ~= 1 or value.job_id ~= record.job_id
        or value.instance_id ~= record.instance_id or value.session_id ~= record.session_id
        or value.project_id ~= record.project_id
        or (value.state ~= "completed" and value.state ~= "failed") then return false end
    if value.artifact_error ~= nil then
        local problem = value.artifact_error
        if not json.is_object(problem) or type(problem.code) ~= "string"
            or #problem.code < 1 or #problem.code > 64
            or type(problem.message) ~= "string" or #problem.message < 1 or #problem.message > 512 then
            return false
        end
    end
    local ids = sidecar_ids(value)
    if ids == nil then return false end
    return true, ids, value.state
end

local function read_job_sidecar(record)
    local value, state = store.read_private_record(job_sidecar_path(record), 64 * 1024)
    if not value then return nil, state end
    local valid, ids, state = valid_job_sidecar(value, record)
    if not valid then return nil, "unreadable" end
    return {state = state, artifact_ids = ids, value = value}, "readable"
end

-- Lua's io.open cannot inspect entries without following links or waiting on a
-- FIFO. Keep the bounded metadata and safe record reads in the platform helper.
-- The spool root is configured by the host; every component below it is checked.
local posix_metadata = [=[
use strict;
use Errno qw(ENOENT);
use Fcntl qw(:DEFAULT :mode :flock);
use Time::HiRes qw(stat lstat);
alarm 3;
my ($root, $relative, $operation, $limit, $expected) = @ARGV;
sub absent { print "absent\n"; exit 0 }
sub meta {
    my @s = lstat $_[0];
    unless (@s) { absent() if $! == ENOENT && $_[1]; die "lstat" }
    return @s;
}
sub identity { return join ':', @_[0,1,2,3,7], map { sprintf '%.9f', $_ } @_[9,10] }
my $path = $root;
my @parts = split '/', $relative;
my $leaf = @parts ? pop @parts : undef;
for my $part ('', @parts) {
    $path .= "/$part" if length $part;
    my @s = meta($path, 1);
    die "directory" unless S_ISDIR($s[2]) && ($s[2] & 0500) == 0500;
}
$path .= "/$leaf" if defined $leaf;
my @s = meta($path, 1);
if ($operation eq 'inventory') {
    die "directory" unless S_ISDIR($s[2]) && ($s[2] & 0500) == 0500;
    opendir my $dir, $path or die "opendir";
    die "directory changed" unless identity(stat $dir) eq identity(@s);
    print "readable\n";
    my $count = 0;
    while (1) {
        $! = 0;
        my $name = readdir $dir;
        if (!defined $name) { die "readdir" if $!; last }
        next if $name eq '.' || $name eq '..';
        die "too many entries" if ++$count > $limit;
        my @child = meta("$path/$name", 0);
        my $kind = S_ISREG($child[2]) && $child[3] == 1 ? 'file' : 'unsafe';
        print unpack('H*', $name), " $kind $child[7] ", identity(@child), "\n";
    }
    die "directory changed" unless identity(meta($path, 0)) eq identity(@s);
} else {
    die "not a private file" unless S_ISREG($s[2]) && $s[3] == 1 && ($s[2] & 0400);
    die "entry changed" if length($expected) && identity(@s) ne $expected;
    sysopen my $file, $path, ($operation eq 'lock' ? O_RDWR : O_RDONLY) | O_NOFOLLOW | O_NONBLOCK
        or die "open";
    die "entry changed" unless identity(stat $file) eq identity(@s);
    if ($operation eq 'lock') {
        flock($file, LOCK_EX | LOCK_NB) or die "lock held";
        print "readable\n";
    } else {
        die "oversize" if $s[7] > $limit;
        my $contents = '';
        while (length($contents) <= $s[7]) {
            my $read = sysread($file, my $chunk, $s[7] + 1 - length($contents));
            die "read" unless defined $read;
            last if !$read;
            $contents .= $chunk;
        }
        die "entry changed" unless length($contents) == $s[7] && identity(stat $file) eq identity(@s)
            && identity(meta($path, 0)) eq identity(@s);
        print "readable\n", $contents;
    }
}
]=]

local powershell_metadata = [=[
$ErrorActionPreference = 'Stop'
function Metadata($Path, $AllowAbsent) {
    try { $item = Get-Item -LiteralPath $Path -Force }
    catch [System.Management.Automation.ItemNotFoundException] {
        if ($AllowAbsent) { 'absent'; exit 0 }
        throw
    }
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse point' }
    return $item
}
function Identity($Item) { return "$($Item.Length):$($Item.CreationTimeUtc.Ticks):$($Item.LastWriteTimeUtc.Ticks)" }
function Hex($Bytes) { return [BitConverter]::ToString($Bytes).Replace('-', '').ToLowerInvariant() }
try {
    $path = $root
    $components = $relative -split '/'
    for ($i = 0; $i -lt $components.Length; $i++) {
        if (!(Metadata $path $true).PSIsContainer) { throw 'Not a directory' }
        $path = [IO.Path]::Combine($path, $components[$i])
    }
    $item = Metadata $path $true
    if ($operation -eq 'inventory') {
        if (!$item.PSIsContainer) { throw 'Not a directory' }
        'readable'
        $count = 0
        foreach ($child in [IO.Directory]::EnumerateFileSystemEntries($path)) {
            if (++$count -gt $limit) { throw 'Too many entries' }
            $info = Get-Item -LiteralPath $child -Force
            $name = Hex ([Text.Encoding]::UTF8.GetBytes($info.Name))
            if ($info.PSIsContainer -or ($info.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                "$name unsafe 0 0"
            } else {
                "$name file $($info.Length) $(Identity $info)"
            }
        }
        if ((Identity (Metadata $path $false)) -ne (Identity $item)) { throw 'Directory changed' }
    } else {
        if ($operation -ne 'read' -or $item.PSIsContainer -or $item.Length -gt $limit -or
            ($expected -and (Identity $item) -ne $expected)) { throw 'Invalid record' }
        $file = [IO.File]::Open($item.FullName, 'Open', 'Read', 'ReadWrite,Delete')
        try {
            $bytes = New-Object byte[] ([int]$item.Length)
            $count = 0
            while ($count -lt $bytes.Length) {
                $n = $file.Read($bytes, $count, $bytes.Length - $count)
                if (!$n) { throw 'Short read' }
                $count += $n
            }
            if ($file.ReadByte() -ne -1 -or (Identity (Metadata $path $false)) -ne (Identity $item)) {
                throw 'Entry changed'
            }
        } finally { $file.Dispose() }
        'readable'
        Hex $bytes
    }
} catch { exit 1 }
exit 0
]=]

local function unhex(value)
    if #value % 2 ~= 0 or value:find("[^0-9a-f]") then return nil end
    return (value:gsub("..", function(pair) return string.char(tonumber(pair, 16)) end))
end

local function relative_under_root(path)
    local prefix = root:sub(-1) == separator and root or root .. separator
    if path:sub(1, #prefix) ~= prefix then return nil end
    local relative = path:sub(#prefix + 1):gsub("\\", "/")
    if relative == "" or relative:find("//", 1, true) or relative:sub(1, 1) == "/"
        or relative:sub(-1) == "/" then return nil end
    for part in relative:gmatch("[^/]+") do
        if part == "." or part == ".." or part:find("[:%z]") then return nil end
    end
    return relative
end

local function parse_inventory_lines(state, next_line, limit)
    local entries, count = {}, 0
    if state == "readable" then
        while true do
            local line = next_line()
            if not line then break end
            local name, kind, size, identity = line:match("^([0-9a-f]+) (%a+) (%d+) ([0-9:.]+)$")
            name, size = name and unhex(name), size and math.tointeger(tonumber(size))
            count = count + 1
            if not name or not size or entries[name] or count > limit then
                return "unreadable", nil, false
            end
            entries[name] = {kind = kind, size = size, identity = identity}
        end
    end
    if state ~= "readable" and state ~= "absent" then
        return "unreadable", nil, false
    end
    return state, entries, true
end

local function metadata_pipe(path, operation, limit, expected)
    local relative = relative_under_root(path)
    if not relative then return nil end
    if windows then
        local script = "$root=" .. win.literal(root) .. "\n$relative=" .. win.literal(relative)
            .. "\n$operation=" .. win.literal(operation) .. "\n$expected=" .. win.literal(expected or "")
            .. "\n$limit=" .. tostring(limit) .. "\n" .. win.files
            .. "\n$files=New-Object McpWindowsFiles\ntry {"
            .. "$out=$files.Metadata($root,$relative,$operation,[int]$limit,$expected);"
            .. "if ($null -ne $out) { [Console]::Write($out) } } finally { $files.Dispose() }"
        return win.capture(script)
    end
    return io.popen("/usr/bin/perl -e " .. quote(posix_metadata) .. " -- " .. quote(root) .. " "
        .. quote(relative) .. " " .. operation .. " " .. tostring(limit) .. " " .. quote(expected or "")
        .. " 2>/dev/null", "r")
end

local function pipe_ok(pipe)
    local ok = pipe:close()
    return ok == true or ok == 0
end

function store.scoped_inventory(path, limit)
    if fast_client and fast_client() then return fast_inventory(path, limit) end
    if windows and type(reaper) == "table" and type(reaper.MCPReaper_ScopedInventory) == "function" then
        local relative = relative_under_root(path)
        if not relative then return "unreadable" end
        local max_entries = math.tointeger(limit) or 512
        if win and win._trace_spawns then
            win._trace_spawns.native_inventory = win._trace_spawns.native_inventory + 1
        end
        local ok, output = reaper.MCPReaper_ScopedInventory(root, relative, max_entries, "")
        if ok == true and type(output) == "string" then
            local lines = output:gmatch("([^\r\n]+)")
            local state, entries, valid = parse_inventory_lines(lines(), lines, max_entries)
            if not valid then return "unreadable" end
            return state, entries
        end
        if output ~= "buffer_too_small" then return "unreadable" end
    end
    local pipe = metadata_pipe(path, "inventory", limit)
    if not pipe then return "unreadable" end
    local state, entries, valid = parse_inventory_lines(pipe:read("*l"), function() return pipe:read("*l") end, limit)
    if not pipe_ok(pipe) or not valid then return "unreadable" end
    return state, entries
end

local function read_private_bytes(path, limit, expected, operation)
    if fast_client and fast_client() then
        -- Lock probing is the only operation that needs the POSIX helper's
        -- kernel-lock branch; on Windows fast mode worker locks are probed by
        -- settle_worker instead.
        if operation == "lock" then return nil, "unreadable" end
        return fast_read_private_bytes(path, limit, expected)
    end
    local pipe = metadata_pipe(path, operation or "read", limit, expected)
    if not pipe then return nil, "unreadable" end
    local state = pipe:read("*l")
    local contents = state == "readable" and pipe:read((windows and 2 * limit or limit) + 2) or nil
    if not pipe_ok(pipe) then return nil, "unreadable" end
    if state == "absent" then return nil, state end
    if state ~= "readable" then return nil, "unreadable" end
    contents = contents or ""
    if windows then contents = unhex(contents:gsub("[\r\n]+$", "")) end
    if not contents or #contents > limit then return nil, "unreadable" end
    return contents, "readable"
end

function store.read_private_record(path, limit, entry)
    local contents, state = read_private_bytes(path, limit or max_record_bytes, entry and entry.identity)
    if not contents then return nil, state end
    local ok, value = pcall(json.decode, contents)
    if not ok or not json.is_object(value) then return nil, "unreadable" end
    return value, state
end

local function known_artifact_entry(name)
    if name == "record.json" or name == "record.json.tmp" or name == "staged.json"
        or name == "reservation.json" or name == "payload" or name == "payload.part"
        or name == ".render-copy.ps1" then
        return true
    end
    local control, temporary = name:match("^(.-%.json)%.([0-9a-f]+)%.tmp$")
    return (control == "staged.json" or control == "reservation.json" or control == "record.json")
        and is_id(temporary)
end

local function staging_artifact_entry(name)
    return name == "staged.json" or name == "reservation.json"
        or name == "payload" or name == "payload.part"
        or name:match("^staged%.json%.[0-9a-f]+%.tmp$") ~= nil
        or name:match("^reservation%.json%.[0-9a-f]+%.tmp$") ~= nil
end

local function artifact_evidence_status(artifact_id, record, sidecar)
    if not is_artifact_id(artifact_id) then return "pending" end
    local artifact_path = artifact_directory(artifact_id)
    local directory_state, entries = store.scoped_inventory(artifact_path, 32)
    if directory_state == "absent" then return "settled" end
    if directory_state ~= "readable" then return "pending_unreadable" end
    local has_record, has_staging, has_other = false, false, false
    for name, entry in pairs(entries) do
        if entry.kind ~= "file" or not known_artifact_entry(name) then return "pending_unknown" end
        if name == "record.json" then has_record = true end
        if staging_artifact_entry(name) then has_staging = true end
        if name ~= "record.json" and not staging_artifact_entry(name) then has_other = true end
    end
    if has_record then
        local manifest = store.read_private_record(path_join(artifact_path, "record.json"), nil, entries["record.json"])
        if not manifest or manifest.version ~= 1 then return "pending_malformed" end
        if manifest.state == "ready" and json.is_object(manifest.artifact)
            and manifest.artifact.artifact_id == artifact_id
            and owner_matches(manifest.artifact.owner, record) then return "ready" end
        if manifest.state == "retired" and manifest.artifact_id == artifact_id
            and owner_matches(manifest.owner, record) then return "retired" end
        return "pending_owner"
    end
    if has_staging or has_other then
        -- A terminal sidecar cannot authorize disposing of still-present private
        -- staging or an abandoned metadata temp.
        if sidecar then return "ack_pending_cleanup" end
        return "pending"
    end
    if sidecar then
        if sidecar.state == "failed" then return "failed_ack" end
        if sidecar.state == "completed" and sidecar.artifact_ids[artifact_id] then return "committed_ack" end
    end
    return "settled"
end

-- A job may be forgotten or pruned only after every private artifact ID has a
-- matching ready/retired owner record, or all staged evidence has disappeared.
-- Staged/reservation/payload files without a matching terminal owner record pin
-- the job through the commit/crash window.
function store.job_artifact_evidence(record)
    local producer = record and record.artifact_producer
    if type(producer) ~= "table" or not json.is_array(producer.artifact_ids) then
        return {settled = true, artifacts = json.array()}
    end
    if record.instance_id ~= instance_id then
        return {settled = false, artifacts = json.array()}
    end
    local rows, settled = json.array(), true
    local sidecar, sidecar_state = read_job_sidecar(record)
    if sidecar_state == "unreadable" then settled = false end
    for _, artifact_id in ipairs(producer.artifact_ids) do
        local status = artifact_evidence_status(artifact_id, record, sidecar)
        rows[#rows + 1] = {artifact_id = artifact_id, status = status}
        if status ~= "ready" and status ~= "retired" and status ~= "settled"
            and status ~= "failed_ack" and status ~= "committed_ack" then settled = false end
    end
    return {settled = settled, artifacts = rows}
end

function store.job_artifact_pending(record)
    return not store.job_artifact_evidence(record).settled
end

local function job_owner(id)
    if type(id) ~= "string" or #id ~= 65 then return end
    local owner, key = id:match("^([0-9a-f]+)%-([0-9a-f]+)$")
    if is_id(owner) and is_id(key) then return owner end
end

artifact_directory = function(id)
    check(is_artifact_id(id), "Invalid artifact ID.")
    return path_join(store.artifacts_directory, id)
end

local function worker_directory(id)
    check(job_owner(id) == instance_id, "The artifact worker job belongs to another instance.")
    return path_join(store.artifact_workers_directory, id)
end

local function private_child(base, name)
    check(type(name) == "string" and #name > 0 and #name <= 128
        and not name:find("[/\\%z]") and name ~= "." and name ~= "..", "Invalid private spool entry name.")
    return path_join(base, name)
end

store.artifact_directory = artifact_directory
store.worker_directory = worker_directory
store.private_child = private_child

local function job_path(owner, id)
    return path_join(path_join(path_join(instances, owner), "jobs"), id .. ".json")
end
store.job_path = job_path

local function manifest_path(owner)
    return path_join(instances, owner .. ".json")
end

-- Native fast mode -----------------------------------------------------------
--
-- After the verified bridge-fs helper is attached, every store operation that
-- can be expressed by the closed reference set goes through the pinned slot
-- protocol. Paths are mapped to typed references here; no caller-supplied path
-- string crosses the native wire. Unknown steady-state destinations fail
-- closed instead of falling back to a blocking PowerShell process. A small
-- set of Lua-owned private control files (render-copy controls and native
-- script wrappers) are written directly because the native contract marks them
-- read-only, and the bridge discovery inventory tree predates that contract.
local fast_tree_names = {
    ["jobs"] = true, ["artifacts-v1"] = true, ["artifact-workers-v1"] = true,
    ["artifact-requests-v1"] = true, ["edit-requests"] = true, ["native-scripts"] = true,
    ["callback-observations"] = true, ["render-workers-v1"] = true,
    ["retired-generations-v1"] = true,
}
local fast_worker_controls = {
    ["request.json"] = "request", ["ready.json"] = "ready", ["sealed.json"] = "sealed",
    ["progress.json"] = "progress", ["cancel.json"] = "cancel", ["finished.json"] = "finished",
    ["error.json"] = "error", ["worker-cleanup.json"] = "worker_cleanup", ["worker.exit"] = "worker_exit",
}
local fast_artifact_names = {
    ["record.json"] = "record", ["record.json.tmp"] = "record_temp",
    ["staged.json"] = "staged", ["reservation.json"] = "reservation",
    ["payload"] = "payload", ["payload.part"] = "payload_part",
    [".render-copy-active"] = "render_copy_active",
    [".render-copy.ps1"] = "render_copy_script",
}
local fast_artifact_owners, fast_worker_owners = {}, {}

local function under(base, filename)
    if type(filename) ~= "string" or #filename <= #base then return nil end
    if filename:sub(1, #base):lower() ~= base:lower() then return nil end
    if filename:sub(#base + 1, #base + 1) ~= separator then return nil end
    return filename:sub(#base + 2)
end

function fast_client()
    if not windows then return nil end
    local client = store.bridge_fs
    if type(client) == "table" and type(client.attached) == "function"
        and (client:attached() or client.closed == true) then return client end
end

function store.fast_mode()
    return fast_client() ~= nil
end

function store.fast_attached()
    return fast_client() ~= nil
end

function store.degraded_mode()
    if not windows then return false end
    local client = store.bridge_fs
    return not (type(client) == "table" and type(client.enabled) == "function" and client:enabled())
end

function store.mode()
    if not windows then return "native" end
    local client = store.bridge_fs
    if type(client) ~= "table" or type(client.enabled) ~= "function" or not client:enabled() then
        return "degraded"
    end
    if client.closed then return "lost" end
    return client:attached() and "fast" or "starting"
end

local function valid_owner(owner)
    return type(owner) == "table" and is_id(owner.instance_id)
        and owner.instance_id == instance_id and is_id(owner.session_id)
        and owner.session_id == session_id and is_id(owner.project_id)
        and type(owner.job_id) == "string" and #owner.job_id == 65
        and owner.job_id:sub(1, 33) == instance_id .. "-"
        and not owner.job_id:sub(34):find("[^0-9a-f]")
end

local function derived_owner(key)
    if not is_id(key) then return nil end
    return {instance_id = instance_id, session_id = session_id,
        project_id = key, job_id = instance_id .. "-" .. key}
end

local function owner_from_record(value)
    if type(value) ~= "table" then return nil end
    if json.is_object(value.owner) then
        if valid_owner(value.owner) then return value.owner end
    end
    if valid_owner(value) then
        return {instance_id = value.instance_id, session_id = value.session_id,
            project_id = value.project_id, job_id = value.job_id}
    end
    local record_instance = value.instance_id or value.journal_instance_id
    if record_instance == instance_id and value.session_id == session_id
        and is_id(value.project_id) then
        -- Edit, artifact-request and native-script journals are project-scoped,
        -- not job-owned. The native write contract still requires a full owner,
        -- so use the deterministic project-bound owner key; it never aliases a
        -- managed job record.
        if type(value.job_id) == "string" and valid_owner(value) then
            return {instance_id = value.instance_id, session_id = value.session_id,
                project_id = value.project_id, job_id = value.job_id}
        end
        return derived_owner(value.project_id)
    end
end

local function parse_json(source)
    if type(source) ~= "string" then return nil end
    local ok, value = pcall(json.decode, source)
    if ok and json.is_object(value) then return value end
end

local function fast_local_json(filename, limit)
    local file = io.open(filename, "rb")
    if not file then return nil end
    local body = file:read((limit or 65536) + 1)
    file:close()
    if not body or #body > (limit or 65536) then return nil end
    return parse_json(body)
end

local function remember_owner(key, value)
    local owner = owner_from_record(value)
    if owner then fast_artifact_owners[key] = owner end
    return owner
end

local function fast_file_ref(filename)
    local rel = under(directory, filename)
    if not rel then
        local name = under(instances, filename)
        if name and name:match("^[0-9a-f]+%.json$") then
            return {kind = "instance_manifest", instance_id = name:sub(1, 32)}
        end
        return nil
    end
    rel = rel:gsub("\\", "/")
    local job, backup = rel:match("^jobs/([0-9a-f]+%-[0-9a-f]+)%.json(%.previous)$")
    if job then return {kind = "job_record", job_id = job, backup = backup ~= ""} end
    job = rel:match("^jobs/([0-9a-f]+%-[0-9a-f]+)%.json$")
    if job then return {kind = "job_record", job_id = job} end
    job = rel:match("^jobs/([0-9a-f]+%-[0-9a-f]+)%.mcp%-artifact%.json$")
    if job then return {kind = "job_sidecar", job_id = job} end
    local id, name = rel:match("^artifacts%-v1/(art1_[0-9a-f]+)/(.+)$")
    if id then
        local named = fast_artifact_names[name]
        if named then
            return {kind = "artifact_file", artifact_id = id, name = named}, {artifact_id = id, name = name}
        end
        return nil
    end
    local request = rel:match("^artifact%-requests%-v1/([0-9a-f]+)%.json$")
    if request then return {kind = "artifact_request", request_id = request} end
    local edit, phase, edit_backup = rel:match("^edit%-requests/edit%-([A-Za-z0-9_%-]+)%.([a-z]+)%.json(%.previous)$")
    if not edit then
        edit, phase = rel:match("^edit%-requests/edit%-([A-Za-z0-9_%-]+)%.([a-z]+)%.json$")
        edit_backup = ""
    end
    if edit and (phase == "started" or phase == "outcome" or phase == "retiring") then
        return {kind = "edit_request", request_id = edit, phase = phase, backup = edit_backup ~= ""}
    end
    local script, script_backup = rel:match("^native%-scripts/([0-9a-f]+%-[0-9a-f]+)%.json(%.previous)$")
    if script then return {kind = "native_script", script_id = script, backup = true} end
    script = rel:match("^native%-scripts/([0-9a-f]+%-[0-9a-f]+)%.json$")
    if script then return {kind = "native_script", script_id = script} end
    script, script_backup = rel:match("^callback%-observations/([0-9a-f]+%-[0-9a-f]+)%.json(%.previous)$")
    if script then return {kind = "native_callback", script_id = script, backup = true} end
    script = rel:match("^callback%-observations/([0-9a-f]+%-[0-9a-f]+)%.json$")
    if script then return {kind = "native_callback", script_id = script} end
    local worker, worker_name = rel:match("^artifact%-workers%-v1/([0-9a-f]+%-[0-9a-f]+)/(.+)$")
    if worker then
        local control = fast_worker_controls[worker_name]
        if control then return {kind = "worker_control", job_id = worker, name = control} end
        local block, extension = worker_name:match("^block%-(%d+)%.([a-z]+)$")
        if block and extension == "part" then
            return {kind = "worker_pcm_block", job_id = worker, block = tonumber(block)}
        end
        return nil
    end
    local token = rel:match("^render%-workers%-v1/(mcp%-render%-[0-9a-f]+)%.json$")
    if token then return {kind = "render_worker", token = token} end
    script = rel:match("^retired%-generations%-v1/([0-9a-f]+)%.json$")
    if script then return {kind = "retired_generation", session_id = script} end
    return nil
end

local function fast_foreign_read_ref(filename)
    local rel = under(instances, filename)
    if not rel then return nil end
    rel = rel:gsub("\\", "/")
    local instance, rest = rel:match("^([0-9a-f]+)/(.+)$")
    if not instance or #instance ~= 32 or instance == instance_id then return nil end
    local function job_ref(job, backup)
        return {kind = "job_record", job_id = job, instance_id = instance,
            backup = backup ~= ""}
    end
    local job, backup = rest:match("^jobs/([0-9a-f]+%-[0-9a-f]+)%.json(%.previous)$")
    if job and job:sub(1, 33) == instance .. "-" then return job_ref(job, backup) end
    job = rest:match("^jobs/([0-9a-f]+%-[0-9a-f]+)%.json$")
    if job and job:sub(1, 33) == instance .. "-" then return job_ref(job, "") end
    job = rest:match("^jobs/([0-9a-f]+%-[0-9a-f]+)%.mcp%-artifact%.json$")
    if job and job:sub(1, 33) == instance .. "-" then
        return {kind = "job_sidecar", job_id = job, instance_id = instance}
    end
    local script, script_backup = rest:match("^native%-scripts/([0-9a-f]+%-[0-9a-f]+)%.json(%.previous)$")
    if script and script:sub(1, 33) == instance .. "-" then
        return {kind = "native_script", script_id = script, instance_id = instance, backup = true}
    end
    script = rest:match("^native%-scripts/([0-9a-f]+%-[0-9a-f]+)%.json$")
    if script and script:sub(1, 33) == instance .. "-" then
        return {kind = "native_script", script_id = script, instance_id = instance}
    end
    script, script_backup = rest:match("^callback%-observations/([0-9a-f]+%-[0-9a-f]+)%.json(%.previous)$")
    if script and script:sub(1, 33) == instance .. "-" then
        return {kind = "native_callback", script_id = script, instance_id = instance, backup = true}
    end
    script = rest:match("^callback%-observations/([0-9a-f]+%-[0-9a-f]+)%.json$")
    if script and script:sub(1, 33) == instance .. "-" then
        return {kind = "native_callback", script_id = script, instance_id = instance}
    end
    return nil
end

local function fast_read_file_ref(filename)
    local ref, extra = fast_file_ref(filename)
    if ref then return ref, extra end
    return fast_foreign_read_ref(filename)
end

local function fast_special_path(filename)
    local rel = under(directory, filename)
    if rel then
        rel = rel:gsub("\\", "/")
        local id, name = rel:match("^artifacts%-v1/(art1_[0-9a-f]+)/(.+)$")
        if id and (name == ".render-copy-active" or name == ".render-copy.ps1"
            or name:match("^staged%.json%.[0-9a-f]+%.tmp$")
            or name:match("^reservation%.json%.[0-9a-f]+%.tmp$")) then
            return {read = true, write = true, artifact_id = id}
        end
        if rel:match("^native%-scripts/[0-9a-f]+%-[0-9a-f]+%.lua$") then
            return {read = true, write = true}
        end
        if rel:match("^artifact%-workers%-v1/[0-9a-f]+%-[0-9a-f]+/worker%.ps1$")
            or rel:match("^artifact%-workers%-v1/[0-9a-f]+%-[0-9a-f]+/worker%.sh$")
            or rel:match("^artifact%-workers%-v1/[0-9a-f]+%-[0-9a-f]+/worker%.exit$")
            or rel:match("^artifact%-workers%-v1/[0-9a-f]+%-[0-9a-f]+/worker%.exit%.part$") then
            return {read = true, write = true}
        end
        if rel == "worker-inspect.ps1" then return {read = true, write = true} end
        local tx_name = rel:match("^mcp%-render%-[0-9a-f]+%.transaction/([^/]+)$")
        if tx_name == "request.json" or tx_name == "candidate.json" or tx_name == "status" then
            return {read = true, write = true}
        end
    end
    local inventory_root = path_join(root, "inventory")
    local inventory_rel = under(inventory_root, filename)
    if inventory_rel then
        for part in inventory_rel:gmatch("[^\\/]+") do
            if part == "." or part == ".." or part:find("[:%z]") then return nil end
        end
        return {read = true, write = true, inventory = true}
    end
    return nil
end

local function fast_directory_ref(filename, owner, mode)
    local rel = under(directory, filename)
    if rel then
        rel = rel:gsub("\\", "/")
        local first, rest = rel:match("^([^/]+)/(.+)$")
        if not first then first, rest = rel, "" end
        if fast_tree_names[first] and rest == "" then
            return {kind = "tree", tree = first}, nil
        end
        if first == "artifacts-v1" then
            local id = rest:match("^(art1_[0-9a-f]+)$")
            if id then
                return {kind = "artifact_dir", artifact_id = id},
                    owner or derived_owner(id:sub(6))
            end
        elseif first == "artifact-workers-v1" then
            local job = rest:match("^[0-9a-f]+%-([0-9a-f]+)$")
            if job and ("artifact-workers-v1/" .. rest) == rel then
                return {kind = "worker_dir", job_id = rest},
                    owner or derived_owner(job)
            end
        elseif rest == "" and mode == "create_new" then
            local token = first:match("^(mcp%-render%-[0-9a-f]+)%.transaction$")
            if token and #token == 43 then
                return {kind = "render_dir", token = token}, owner_from_record(owner)
            end
        end
    end
    local inventory_root = path_join(root, "inventory")
    local normalized = type(filename) == "string" and filename:gsub("[\\/]+$", "") or nil
    if normalized and (normalized:lower() == inventory_root:lower() or under(inventory_root, normalized)) then
        return {direct = true}
    end
    return nil
end

local function fast_unhex(value)
    if type(value) ~= "string" or #value % 2 ~= 0 or value:find("[^0-9a-f]") then return nil end
    return (value:gsub("..", function(pair) return string.char(tonumber(pair, 16)) end))
end

local function fast_await(client, operation, fields, options)
    local ok, response = pcall(client.await, client, operation, fields, options)
    if not ok then
        store.last_fast_error = tostring(response)
        return nil, tostring(response)
    end
    return response
end

local function fast_read_batch(client, ref_, offset, maximum, expected, inventory_limit)
    local response, failure = fast_await(client, "read_batch", {
        refs = json.array({{ref = ref_, offset = offset or 0, max_bytes = maximum,
            expected_identity = expected}}), inventory_limit = inventory_limit or 1,
    }, {timeout_ms = 5000, retries = 1})
    if not response then return nil, "unreadable", failure end
    local row = response.result and response.result.reads and response.result.reads[1]
    if type(row) ~= "table" then return nil, "unreadable", response.error end
    if row.status == "absent" then return nil, "absent" end
    if row.status ~= "ok" then return nil, "unreadable", row.error end
    return row, "readable"
end

local function fast_read_ref(ref_, limit, expected)
    local client = fast_client()
    if not client then return nil, "unreadable" end
    limit = limit or max_record_bytes
    if type(limit) ~= "number" or limit < 0 then return nil, "unreadable" end
    local chunks, offset, identity, size = {}, 0, nil, nil
    local chunk_limit = 256 * 1024
    local first = true
    while true do
        local maximum = math.min(chunk_limit, (limit + 1) - offset)
        if maximum < 1 then maximum = 1 end
        local row, state, problem = fast_read_batch(client, ref_, offset, maximum,
            first and expected or identity)
        if not row then return nil, state, problem end
        if type(row.size) ~= "number" or type(row.offset) ~= "number"
            or type(row.identity) ~= "string" then return nil, "unreadable" end
        if row.offset ~= offset then return nil, "unreadable" end
        if size == nil then
            size = row.size
            identity = row.identity
            if size > limit then return nil, "unreadable" end
        elseif size ~= row.size or identity ~= row.identity then
            return nil, "unreadable"
        end
        local bytes = fast_unhex(row.bytes_hex)
        if not bytes then return nil, "unreadable" end
        local wanted = math.min(size - offset, maximum)
        if #bytes ~= wanted then return nil, "unreadable" end
        if #bytes > 0 then chunks[#chunks + 1] = bytes end
        offset = offset + #bytes
        first = false
        if offset >= size then break end
        if offset > limit then return nil, "unreadable" end
    end
    return table.concat(chunks), "readable", {identity = identity, size = size}
end

local function fast_direct_read(filename, limit)
    local file, _, code = io.open(filename, "rb")
    if not file then return nil, code == 2 and "absent" or "unreadable" end
    local size = file:seek("end")
    if not size or size > (limit or max_record_bytes) then file:close(); return nil, "unreadable" end
    file:seek("set", 0)
    local bytes = size > 0 and file:read(size) or ""
    file:close()
    if type(bytes) ~= "string" or #bytes ~= size then return nil, "unreadable" end
    return bytes, "readable"
end

local function fast_direct_write(filename, source, limit)
    if type(source) ~= "string" or #source > (limit or max_record_bytes) then return false end
    local temporary = filename .. "." .. session_id .. ".tmp"
    os.remove(temporary)
    local file, failure = io.open(temporary, "wb")
    if not file then return false, failure end
    local written = file:write(source)
    local closed = file:close()
    if not (written and closed) then os.remove(temporary); return false end
    if not os.rename(temporary, filename) then
        -- Private render/control files may already exist on a retry. Replacing
        -- that exact derived name is bounded to the validated artifact path.
        os.remove(filename)
        if not os.rename(temporary, filename) then os.remove(temporary); return false end
    end
    return true
end

local function fast_artifact_owner(id)
    local cached = fast_artifact_owners[id]
    if cached then return cached end
    local base = {
        {kind = "artifact_file", artifact_id = id, name = "reservation"},
        {kind = "artifact_file", artifact_id = id, name = "staged"},
        {kind = "artifact_file", artifact_id = id, name = "record"},
    }
    for _, ref_ in ipairs(base) do
        local bytes = fast_read_ref(ref_, 64 * 1024)
        local value = bytes and parse_json(bytes)
        local owner = value and owner_from_record(value)
        if not owner and value and json.is_object(value.artifact) then
            owner = owner_from_record(value.artifact)
        end
        if owner then fast_artifact_owners[id] = owner; return owner end
    end
end

local function fast_worker_owner(job)
    local cached = fast_worker_owners[job]
    if cached then return cached end
    for _, name in ipairs({"request", "worker_cleanup"}) do
        local bytes = fast_read_ref({kind = "worker_control", job_id = job, name = name}, 16 * 1024)
        local value = bytes and parse_json(bytes)
        local owner = value and owner_from_record(value)
        if owner then fast_worker_owners[job] = owner; return owner end
    end
end

local function fast_owner_for(ref_, value, explicit)
    if valid_owner(explicit) then return explicit end
    local owner = owner_from_record(value)
    if owner then return owner end
    if type(ref_) == "table" then
        if ref_.kind == "artifact_file" then return fast_artifact_owner(ref_.artifact_id) end
        if ref_.kind == "worker_control" or ref_.kind == "worker_pcm_block" then
            return fast_worker_owner(ref_.job_id)
        end
        if ref_.kind == "job_record" or ref_.kind == "job_sidecar" then
            local id = ref_.job_id
            local project = type(id) == "string" and id:match("%-(%x+)$")
            if project then return derived_owner(project) end
        end
        if ref_.kind == "artifact_request" then
            local bytes = fast_read_ref(ref_, 16 * 1024)
            local record = bytes and parse_json(bytes)
            local found = record and owner_from_record(record)
            if found then return found end
        end
        if ref_.kind == "edit_request" or ref_.kind == "native_script"
            or ref_.kind == "native_callback" then
            local bytes = fast_read_ref(ref_, 16 * 1024)
            local record = bytes and parse_json(bytes)
            local found = record and owner_from_record(record)
            if found then return found end
            if ref_.kind == "native_callback" and record and is_id(record.project_id) then
                local script = fast_read_ref({kind = "native_script", script_id = ref_.script_id}, 16 * 1024)
                local parent = script and parse_json(script)
                found = parent and owner_from_record(parent)
                if found then return found end
                if ref_.script_id:sub(1, 33) == instance_id .. "-" then
                    return derived_owner(record.project_id)
                end
            end
        end
    end
end

local function fast_stream_write(client, ref_, owner, source, mode, expected)
    local stream_id = client:new_id()
    local options = {timeout_ms = 8000, retries = 1}
    local response, failure = fast_await(client, "stream", {
        stream_id = stream_id, action = "create", mode = mode or "replace",
        ref = ref_, owner = owner, expected_identity = expected,
    }, options)
    if not response or response.status ~= "applied" then
        return false, failure or (response and response.error and response.error.message)
    end
    local offset = 0
    while offset < #source do
        local block = source:sub(offset + 1, math.min(#source, offset + 65536))
        response, failure = fast_await(client, "stream", {
            stream_id = stream_id, action = "append", ref = ref_, owner = owner,
            offset = offset, data_hex = (block:gsub("(.)", function(pair)
                return ("%02x"):format(pair:byte())
            end)),
        }, options)
        if not response or response.status ~= "applied" then
            fast_await(client, "stream", {stream_id = stream_id, action = "abort",
                ref = ref_, owner = owner}, options)
            return false, failure or (response and response.error and response.error.message)
        end
        offset = offset + #block
    end
    response, failure = fast_await(client, "stream", {
        stream_id = stream_id, action = "seal", ref = ref_, owner = owner,
        expected_bytes = #source,
    }, options)
    if not response or response.status ~= "applied"
        or not (response.result and response.result.durable == true) then
        fast_await(client, "stream", {stream_id = stream_id, action = "abort",
            ref = ref_, owner = owner}, options)
        return false, failure or (response and response.error and response.error.message)
    end
    return true
end

local function fast_write_bytes(filename, source, limit, mode, owner)
    if type(source) ~= "string" or #source > (limit or max_record_bytes) then return false end
    local special = fast_special_path(filename)
    if special then
        if special.inventory then
            -- Discovery inventories are not part of the native closed tree; keep
            -- the existing bounded private-spool publication in fast mode.
            return fast_direct_write(filename, source, limit)
        end
        if special.write then return fast_direct_write(filename, source, limit) end
    end
    local client = fast_client()
    if not client then return false end
    local ref_, extra = fast_file_ref(filename)
    if not ref_ then return false end
    local value = parse_json(source)
    if ref_.kind == "artifact_file" and extra and extra.artifact_id then
        remember_owner(extra.artifact_id, value)
    end
    local expected
    if ref_.kind == "native_script" and value and value.unregistered == true
        and value.instance_id == instance_id and value.session_id ~= session_id
        and value.script_id == ref_.script_id and is_id(value.project_id) then
        -- The old action owns its exit status. Only settle cleanup of that
        -- exact terminal record, using the current generation for the write.
        local bytes, _, stamp = fast_read_ref(ref_, 64 * 1024)
        local previous = bytes and parse_json(bytes)
        if not previous or not stamp or not previous.cleanup_pending
            or previous.script_id ~= value.script_id or previous.session_id ~= value.session_id
            or previous.instance_id ~= instance_id or previous.project_id ~= value.project_id
            or previous.profile ~= value.profile or previous.state ~= value.state
            or not (value.state == "completed" or value.state == "failed"
                or value.state == "stopped" or value.state == "lost") then return false end
        owner, expected = derived_owner(value.project_id), stamp.identity
    else
        owner = fast_owner_for(ref_, value, owner)
    end
    if not owner then return false end
    mode = mode or "replace"
    if #source > 256 * 1024 then
        return fast_stream_write(client, ref_, owner, source, mode)
    end
    local hex = source:gsub("(.)", function(pair) return ("%02x"):format(pair:byte()) end)
    local response, failure = fast_await(client, "write_batch", {
        owner = owner,
        entries = json.array({{ref = ref_, mode = mode, data_hex = hex, expected_identity = expected}}),
    }, {timeout_ms = 8000, retries = 1})
    if not response then return false, failure end
    local row = response.result and response.result.writes and response.result.writes[1]
    if response.status == "applied" and type(row) == "table" and row.status == "applied"
        and row.durable == true then return true end
    local problem = row and row.error and row.error.message
        or response.error and response.error.message or response.status
    store.last_fast_error = problem
    return false, problem
end

function fast_inventory(filename, limit)
    local client = fast_client()
    if not client then return "unreadable" end
    limit = math.min(limit or 512, 512)
    local ref_
    if filename:lower() == instances:lower() then
        ref_ = {kind = "inventory", tree = "instances"}
    end
    local rel = under(directory, filename)
    if rel then
        rel = rel:gsub("\\", "/")
        local first, rest = rel:match("^([^/]+)/(.+)$")
        if not first then first, rest = rel, "" end
        if fast_tree_names[first] then
            ref_ = {kind = "inventory", tree = first}
            if first == "artifacts-v1" and rest ~= "" and rest:match("^art1_[0-9a-f]+$") then
                ref_.artifact_id = rest
            elseif first == "artifact-workers-v1" and rest ~= "" then
                ref_.job_id = rest
            elseif rest ~= "" then
                return "unreadable"
            end
        end
    end
    if not ref_ then
        local foreign = under(instances, filename)
        if foreign then
            foreign = foreign:gsub("\\", "/")
            local instance, tree = foreign:match("^([0-9a-f]+)/([^/]+)$")
            if instance and #instance == 32
                and (tree == "jobs" or tree == "native-scripts"
                    or tree == "callback-observations") then
                ref_ = {kind = "inventory", tree = tree, instance_id = instance}
            end
        end
    end
    if not ref_ then return "unreadable" end
    local response, failure = fast_await(client, "read_batch", {
        refs = json.array({{ref = ref_, offset = 0, max_bytes = limit}}),
        inventory_limit = limit,
    }, {timeout_ms = 5000, retries = 1})
    if not response then return "unreadable" end
    local row = response.result and response.result.reads and response.result.reads[1]
    if type(row) ~= "table" then return "unreadable" end
    -- Match parse_inventory_lines for journals not yet created by a first write.
    if row.status == "absent" then return "absent", {} end
    if row.status ~= "ok" or not json.is_array(row.entries) then return "unreadable" end
    local entries = {}
    for _, entry in ipairs(row.entries) do
        if type(entry.name) ~= "string" or entries[entry.name] then return "unreadable" end
        if entry.kind ~= "file" and entry.kind ~= "directory" then return "unreadable" end
        entries[entry.name] = {
            kind = entry.kind == "file" and "file"
                or (ref_.tree == "instances" and "directory" or "unsafe"),
            size = type(entry.size) == "number" and math.tointeger(entry.size) or 0,
            identity = entry.identity,
        }
    end
    return "readable", entries
end

function store.instances(limit)
    local seen, result = {}, {}
    if fast_client and fast_client() then
        local state, entries = fast_inventory(instances, limit or 512)
        if state == "readable" then
            for name in pairs(entries) do
                if is_id(name) then seen[name] = true end
            end
        end
    elseif type(reaper.EnumerateSubdirectories) == "function" then
        reaper.EnumerateSubdirectories(instances, -1)
        local index = 0
        while true do
            local name = reaper.EnumerateSubdirectories(instances, index)
            if not name then break end
            if is_id(name) then seen[name] = true end
            index = index + 1
        end
    end
    for name in pairs(seen) do result[#result + 1] = name end
    table.sort(result)
    return result
end

function fast_ensure_directory(filename, mode, owner)
    local client = fast_client()
    if not client then return false end
    local ref_, resolved_owner = fast_directory_ref(filename, owner, mode)
    if not ref_ then return false end
    if ref_.direct then
        local ok = windows_directory(filename, ref_.exclusive)
        return ok
    end
    local fields = {mode = mode or "ensure", ref = ref_}
    if ref_.kind ~= "tree" then
        local parent = ref_.kind == "worker_dir" and "artifact-workers-v1"
            or ref_.kind == "artifact_dir" and "artifacts-v1" or nil
        if parent then
            fast_await(client, "reserve_dir",
                {mode = "ensure", ref = {kind = "tree", tree = parent}},
                {timeout_ms = 5000, retries = 1})
        end
        resolved_owner = fast_owner_for(ref_, nil, resolved_owner)
        if not resolved_owner then return false end
        fields.owner = resolved_owner
    end
    local response, failure = fast_await(client, "reserve_dir", fields,
        {timeout_ms = 5000, retries = 1})
    if not response then
        store.last_fast_error = failure
        return false
    end
    if response.status == "applied" then return true end
    store.last_fast_error = response.error and response.error.message or response.status
    return false
end

local function fast_manifest(owner)
    local client = fast_client()
    if not client then return nil end
    local owner_id = owner or instance_id
    if not is_id(owner_id) then return nil end
    local bytes = fast_read_ref({kind = "instance_manifest", instance_id = owner_id}, 64 * 1024)
    return bytes and parse_json(bytes)
end

local function fast_heartbeat(stopping, force)
    local client = fast_client()
    if not client then return nil end
    if not client:attached() then return false end
    return client:heartbeat(stopping, force and {force = true} or nil)
end

local function fast_retire_generation(reason)
    local client = fast_client()
    if not client then return nil end
    if client.drained then return true end
    return false
end

function fast_read_private_bytes(filename, limit, expected)
    local special = fast_special_path(filename)
    if special then
        if special.read then return fast_direct_read(filename, limit) end
    end
    local ref_ = fast_read_file_ref(filename)
    if not ref_ then return nil, "unreadable" end
    local bytes, state, detail = fast_read_ref(ref_, limit, expected)
    if bytes then
        local value = parse_json(bytes)
        local key = ref_.artifact_id
        if key and value then remember_owner(key, value) end
        if ref_.kind == "worker_control" and value then fast_worker_owners[ref_.job_id] = owner_from_record(value) end
    end
    return bytes, state, detail
end

local StreamProxy = {}
StreamProxy.__index = StreamProxy
function StreamProxy:write(bytes)
    if self.finished then return nil, "The private stream is already sealed or aborted." end
    if type(bytes) ~= "string" or #bytes == 0 then return nil, "Invalid private stream block." end
    local offset = self.offset
    local cursor = 0
    while cursor < #bytes do
        local block = bytes:sub(cursor + 1, math.min(#bytes, cursor + 65536))
        local response, failure = fast_await(self.client, "stream", {
            stream_id = self.stream_id, action = "append", ref = self.ref,
            owner = self.owner, offset = offset,
            data_hex = (block:gsub("(.)", function(pair) return ("%02x"):format(pair:byte()) end)),
        }, {timeout_ms = 8000, retries = 1})
        if not response or response.status ~= "applied"
            or not (response.result and response.result.offset == offset + #block) then
            return nil, failure or (response and response.error and response.error.message)
                or "The private stream append was not acknowledged."
        end
        offset = offset + #block
        cursor = cursor + #block
    end
    self.offset = offset
    return offset
end
function StreamProxy:close()
    self.closed = true
    return true
end
function StreamProxy:seal(expected_bytes)
    if self.finished then return nil, "The private stream is already finished." end
    if expected_bytes ~= nil and expected_bytes ~= self.offset then
        return nil, "The private stream byte count does not match its reservation."
    end
    local response, failure = fast_await(self.client, "stream", {
        stream_id = self.stream_id, action = "seal", ref = self.ref,
        owner = self.owner, expected_bytes = self.offset,
    }, {timeout_ms = 15000, retries = 1})
    if not response or response.status ~= "applied"
        or not (response.result and response.result.durable == true) then
        return nil, failure or (response and response.error and response.error.message)
            or "The private stream seal was not durable."
    end
    self.finished, self.durable = true, true
    return true, response.result
end
function StreamProxy:abort()
    if self.finished then return true end
    self.finished = true
    local response = fast_await(self.client, "stream", {
        stream_id = self.stream_id, action = "abort", ref = self.ref, owner = self.owner,
    }, {timeout_ms = 5000, retries = 0})
    return response ~= nil and (response.status == "applied" or response.status == "absent")
end

function store.open_private_stream(filename, owner, options)
    options = options or {}
    local client = fast_client()
    if not client then return nil, "bridge-fs fast mode is not attached." end
    local ref_ = fast_file_ref(filename)
    if not ref_ or ref_.kind == "instance_manifest" or ref_.kind == "inventory" then
        return nil, "The private stream destination is not a supported native reference."
    end
    owner = fast_owner_for(ref_, nil, owner or options.owner)
    if not owner then return nil, "The private stream owner is unavailable." end
    local stream_id = client:new_id()
    local response, failure = fast_await(client, "stream", {
        stream_id = stream_id, action = "create", mode = options.mode or "create_new",
        ref = ref_, owner = owner, expected_identity = options.expected_identity,
    }, {timeout_ms = 8000, retries = 1})
    if not response or response.status ~= "applied" then
        return nil, failure or (response and response.error and response.error.message)
            or "The private stream could not be created."
    end
    return setmetatable({
        client = client, stream_id = stream_id, ref = ref_, owner = owner,
        offset = 0, durable = false,
    }, StreamProxy)
end

function store.write_worker_pcm(directory_name, block, owner, source)
    check(type(block) == "number" and block >= 0 and block <= 999999, "Invalid worker PCM block.")
    local filename = path_join(directory_name, "block-" .. tostring(block) .. ".part")
    local stream, failure = store.open_private_stream(filename, owner, {mode = "create_new"})
    if not stream then return false, failure end
    local written, problem = stream:write(source)
    if not written then pcall(stream.abort, stream); return false, problem end
    stream:close()
    local sealed, seal_failure = stream:seal(#source)
    if not sealed then return false, seal_failure end
    return true
end

local function read_bytes(path, limit)
    limit = limit or max_record_bytes
    if fast_client and fast_client() and not fast_suspend then
        local bytes = fast_read_private_bytes(path, limit)
        return bytes
    end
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

-- POSIX Lua cannot specify 0600 at creation. Reserve private files in
-- batches beside their destinations so heartbeat and capture progress writes
-- do not each spawn a shell. Never open an occupied slot for truncation.
local reserve_script = [=[
use strict;
use Fcntl qw(O_CREAT O_EXCL O_WRONLY);
umask 077;
my ($prefix, $count) = @ARGV;
open(my $random, "<", "/dev/urandom") or exit 1;
read($random, my $bytes, 16) == 16 or exit 1;
my $marker = unpack("H*", $bytes);
my $dir = "$prefix.$$";
mkdir($dir, 0700) or exit 1;
my $created = 0;
for my $i (1 .. $count) {
    sysopen(my $fh, "$dir/$i", O_CREAT | O_EXCL | O_WRONLY, 0600) or last;
    unless (print($fh "$marker:$i") && close($fh)) {
        unlink "$dir/$i";
        last;
    }
    ++$created;
}
print "$$:$created:$marker\n";
]=]
local batch_size = 32
local manifests, progress_files = {}, {}

local function reserve(batch, parent)
    local prefix = path_join(parent, ".mcp-stage-" .. session_id)
    -- Output is one short line. Start the next reservation one write early.
    batch.pending = io.popen("/usr/bin/perl -e " .. quote(reserve_script)
        .. " -- " .. quote(prefix) .. " " .. batch_size, "r")
    batch.prefix = prefix
end

local function collect(batch)
    local pipe = batch.pending
    if not pipe then return end
    batch.pending = nil
    local reply = pipe:read("*l") or ""
    pipe:close()
    local pid, count, marker = reply:match("^(%d+):(%d+):(%x+)$")
    if not pid or #marker ~= 32 or tonumber(count) > batch_size then return end
    batch.directory = batch.prefix .. "." .. pid
    batch.marker, batch.left = marker, tonumber(count)
end

-- Check the one-use marker on the opened file before writing or removing it.
-- Leave missing or replaced entries alone, including during shutdown.
local function open_slot(batch, i)
    local path = path_join(batch.directory, tostring(i))
    local marker = batch.marker .. ":" .. i
    local file = io.open(path, "r+b")
    if file and file:seek("end") == #marker and file:seek("set", 0)
        and file:read(#marker) == marker and file:seek("set", 0) then
        return file, path
    end
    if file then file:close() end
end

local function discard_slots(batch)
    collect(batch)
    if not batch.directory then return end
    for i = 1, batch.left do
        local file, path = open_slot(batch, i)
        if file then file:close(); os.remove(path) end
    end
    os.remove(batch.directory)
    batch.directory = nil
end

local function take_slot(batch, parent)
    if not batch.directory then
        if not batch.pending then reserve(batch, parent) end
        collect(batch)
        if not batch.directory then return end
    end
    if batch.left > 0 then
        local file, path = open_slot(batch, batch.left)
        batch.left = batch.left - 1
        if file then return file, path end
    end
    discard_slots(batch)
end

local function commit_bytes(file, temporary, path, source, private)
    local written = file:write(source)
    local closed = file:close()
    if written and closed then
        if private and private_sync then
            local synced, problem = pcall(private_sync, temporary)
            if not synced or problem ~= true then
                os.remove(temporary)
                return false
            end
        end
        if store.replace_file(temporary, path) then return true end
    end
    os.remove(temporary)
    return false
end

local function publish_reserved(batch, parent, path, value)
    local source = json.encode(value)
    if #source > max_record_bytes then return false end
    -- r+b overwrites the marker without truncation. Use the ordinary
    -- publisher if a record could be shorter than the marker and index.
    if #source < 32 + 1 + #tostring(batch_size) then return nil end
    local file, temporary = take_slot(batch, parent)
    if not file then return nil end
    local ok = commit_bytes(file, temporary, path, source, true)
    if batch.left == 0 then
        discard_slots(batch)
        if ok then reserve(batch, parent) end
    end
    return ok
end

local function publish_bytes(path, source, limit, private, owner, mode)
    if #source > (limit or max_record_bytes) then return false end
    if fast_client and fast_client() and not fast_suspend then
        return fast_write_bytes(path, source, limit, mode or "replace", owner)
    end
    local temporary = path .. "." .. session_id .. ".tmp"
    if windows and private and not private_sync then
        os.remove(temporary)
        return win.private_publish(temporary, path, source)
    end
    if private then
        os.remove(temporary)
        if not private_create(temporary) then return false end
    end
    local file = io.open(temporary, windows and private and "r+b" or "wb")
    if not file then
        os.remove(temporary)
        return false
    end
    return commit_bytes(file, temporary, path, source, private)
end

-- Windows CRT rename cannot replace an existing destination. Publish with one
-- same-volume replacement and leave the current record intact on failure.
local function replace_file(temporary, path)
    if os.rename(temporary, path) then return true end
    if not windows then return false end
    return win.replace_file(temporary, path)
end

store.replace_file = replace_file

local function publish(path, value, limit, private, owner, mode)
    return publish_bytes(path, json.encode(value), limit, private, owner, mode)
end

read_current = function(path, limit)
    if fast_client and fast_client() and not fast_suspend then
        local bytes, state = fast_read_private_bytes(path, limit or max_record_bytes)
        if not bytes and state == "absent" then
            local backup = fast_read_file_ref(path .. ".previous")
            if backup then
                bytes = fast_read_ref(backup, limit or max_record_bytes)
            end
        end
        if not bytes then return nil end
        local ok, value = pcall(json.decode, bytes)
        if ok and json.is_object(value) then return value end
        return nil
    end
    local value = read(path, limit)
    if value or not windows then return value end
    local primary, _, code = io.open(path, "rb")
    if primary then primary:close() end
    if code == 2 and reaper.file_exists and reaper.file_exists(path .. ".previous") then
        local _, primary_state = read_private_bytes(path, limit or max_record_bytes)
        if primary_state == "absent" then return store.read_private_record(path .. ".previous", limit) end
    end
end

local enumerate

local max_control_bytes = 16 * 1024
local function control_path(directory_name, name)
    check(type(directory_name) == "string" and #directory_name > 0, "Invalid private control directory.")
    check(type(name) == "string" and name:match("^[a-z0-9%-]+%.json$") and #name <= 96,
        "Invalid private control file name.")
    return path_join(directory_name, name)
end

function store.publish_control(directory_name, name, value)
    local encoded = json.encode(value)
    check(#encoded <= max_control_bytes,
        "The private artifact worker control message exceeds 16 KiB.")
    return publish_bytes(control_path(directory_name, name), encoded, max_control_bytes, true,
        owner_from_record(value))
end

function store.read_control(directory_name, name)
    return read_current(control_path(directory_name, name), max_control_bytes)
end

function store.remove_control(directory_name, name)
    return os.remove(control_path(directory_name, name))
end

local worker_control = {
    ["request.json"] = true, ["ready.json"] = true, ["sealed.json"] = true, ["progress.json"] = true,
    ["cancel.json"] = true, ["finished.json"] = true, ["error.json"] = true, ["worker-cleanup.json"] = true,
}
local worker_files = {
    ["input.part"] = true, ["waveform.part"] = true, ["worker.sh"] = true, ["worker.ps1"] = true,
    ["worker.pid"] = true, ["worker.pid.part"] = true, ["worker.exit"] = true, ["worker.exit.part"] = true,
    ["worker.log"] = true, ["worker.log.err"] = true, [".worker.lock"] = true, ["worker.exec"] = true,
    [".ready.json.tmp"] = true, [".progress.json.tmp"] = true, [".error.json.tmp"] = true,
    [".finished.json.tmp"] = true, [".waveform.part.tmp"] = true,
}

local function known_worker_entry(name)
    if worker_files[name] or worker_control[name] or name:match("^block%-%d+%.pcm$")
        or name:match("^block%-%d+%.part$") then return true end
    local control, temporary = name:match("^(.-%.json)%.([0-9a-f]+)%.tmp$")
    return worker_control[control] and is_id(temporary) or false
end

local function preflight_cleanup(path, limit, allowed)
    local state, entries = store.scoped_inventory(path, limit)
    if state ~= "readable" then return nil, state end
    for name, entry in pairs(entries) do
        if entry.kind ~= "file" or not allowed(name) then return nil, "Contested private directory entry." end
    end
    return entries
end

local function remove_preflighted(path, limit, entries, evidence)
    local state, current = store.scoped_inventory(path, limit)
    if state ~= "readable" then return false, "Could not recheck the private cleanup directory." end
    for name, entry in pairs(current) do
        if not entries[name] or entry.identity ~= entries[name].identity then
            return false, "The private cleanup directory changed."
        end
    end
    for name in pairs(entries) do
        if not current[name] then return false, "The private cleanup directory changed." end
    end
    local function remove(name)
        local filename = path_join(path, name)
        local removed, reason = os.remove(filename)
        local os_name = name == "worker.exec" and reaper.GetOS and reaper.GetOS() or ""
        if not removed and (os_name:match("^OSX") or os_name:match("^macOS")) then
            -- The macOS supervisor may have ended while its verified execute
            -- snapshot was still protected. Never clear flags on a target link.
            local unlocked = os.execute("/usr/bin/chflags -h nouchg " .. quote(filename) .. " 2>/dev/null")
            if unlocked == true or unlocked == 0 then removed, reason = os.remove(filename) end
        end
        if not removed then return false, reason end
        return true
    end
    for name in pairs(entries) do
        if not evidence or not evidence[name] then
            local removed, reason = remove(name)
            if not removed then return false, reason end
        end
    end
    if evidence then
        for _, name in ipairs({"worker.exit", "request.json", "worker-cleanup.json"}) do
            if entries[name] then
                local removed, reason = remove(name)
                if not removed then return false, reason end
            end
        end
    end
    local removed, reason = os.remove(path)
    return removed == true, reason
end

function store.remove_artifact_directory(id)
    local path = artifact_directory(id)
    local entries, state = preflight_cleanup(path, 32, known_artifact_entry)
    if not entries then return state == "absent", state end
    return remove_preflighted(path, 32, entries)
end

local function valid_worker_owner(id, owner)
    return type(owner) == "table" and owner.instance_id == instance_id and owner.job_id == id
        and is_id(owner.session_id) and is_id(owner.project_id)
end

local function worker_request(path, owner, entry)
    local request, state = store.read_private_record(path_join(path, "request.json"), max_control_bytes, entry)
    if request and request.protocol == 1 and request.event == "capture" and owner_matches(request.owner, owner) then
        return true
    end
    return false, state
end

local function worker_lock_free(path, lock)
    local locked, state = read_private_bytes(path_join(path, ".worker.lock"), 0, lock and lock.identity, "lock")
    if not locked and (lock or state ~= "absent") then
        return false, "The worker lock is unavailable or still held."
    end
    return true
end

local function worker_exit(path, entries)
    local exit = entries and entries["worker.exit"]
    local exited = read_private_bytes(path_join(path, "worker.exit"), 16, exit and exit.identity)
    if not exited or not exited:match("^%d%d?%d?\n$") or tonumber(exited) > 255 then
        return false, "The owned worker exit is not confirmed."
    end
    return worker_lock_free(path, entries and entries[".worker.lock"])
end

local function worker_cleanup_marker(path, owner, entry)
    local marker = store.read_private_record(path_join(path, "worker-cleanup.json"), max_control_bytes, entry)
    return marker and marker.protocol == 1 and marker.event == "cleanup_confirmed" and owner_matches(marker.owner, owner)
end

local function windows_cleanup_state(path, owner, remove, unlaunched, artifact_id)
    return win.run("$targetDirectory=" .. win.literal(path)
        .. "\n$spool=" .. win.literal(root)
        .. "\n$ownerInput=" .. win.literal(json.encode(owner))
        .. "\n$remove=$" .. tostring(remove == true)
        .. "\n$unlaunched=$" .. tostring(unlaunched == true) .. "\n"
        .. "$artifactId=" .. win.literal(artifact_id or "") .. "\n"
        .. win.files .. windows_cleanup)
end

local function fast_settle_worker(action, id, owner, unlaunched)
    local client = fast_client()
    if not client then return nil end
    local response, failure = fast_await(client, "settle_worker", {
        action = action, job_id = id, owner = owner, unlaunched = unlaunched == true,
    }, {timeout_ms = 8000, retries = 1})
    if not response then return nil, failure end
    if response.status == "applied" then return response.result or {}, "applied", response end
    if response.status == "absent" then return {}, "absent", response end
    return nil, response.error and response.error.message or response.status, response
end

function store.remove_artifact_staging(id, owner)
    if not windows then return false end
    if fast_client and fast_client() then
        local client = fast_client()
        local response, failure = fast_await(client, "discard_staging", {
            artifact_id = id, owner = owner,
        }, {timeout_ms = 8000, retries = 1})
        if not response then return false, failure end
        if response.status == "applied" or response.status == "absent" then return true end
        return false, response.error and response.error.message or response.status
    end
    return windows_cleanup_state(artifact_directory(id), owner, true, false, id)
end

local function fast_worker_probe(id, owner)
    local result, state, response = fast_settle_worker("probe", id, owner, false)
    return result, state, response
end

local function fast_worker_exit_confirmed(id, owner)
    local result, state = fast_worker_probe(id, owner)
    if state == "absent" then return true end
    if state ~= "applied" or type(result) ~= "table" then
        return false, "The worker directory is unavailable or contested."
    end
    local names = {}
    for _, entry in ipairs(result.entries or {}) do names[entry.name] = entry end
    if not names["worker.exit"] then return false, "The owned worker exit is not confirmed." end
    local exited = fast_read_ref({kind = "worker_control", job_id = id, name = "worker_exit"}, 16)
    if not exited or not exited:match("^%d%d?%d?\n$") or tonumber(exited) > 255 then
        return false, "The owned worker exit is not confirmed."
    end
    if result.lock == "held" or result.lock == "contested" then
        return false, "The worker lock is unavailable or still held."
    end
    local request = fast_read_ref({kind = "worker_control", job_id = id, name = "request"}, 16 * 1024)
    local record = request and parse_json(request)
    if record and record.protocol == 1 and record.event == "capture"
        and owner_matches(record.owner, owner) then return true end
    local marker = fast_read_ref({kind = "worker_control", job_id = id, name = "worker_cleanup"}, 16 * 1024)
    local proof = marker and parse_json(marker)
    if proof and proof.protocol == 1 and proof.event == "cleanup_confirmed"
        and owner_matches(proof.owner, owner) then return true end
    return false, "The worker request owner is contested."
end

function store.worker_exit_present(id, owner)
    if fast_client and fast_client() then
        if not valid_worker_owner(id, owner) then return nil end
        local bytes, state = fast_read_ref({kind = "worker_control", job_id = id,
            name = "worker_exit"}, 16)
        if state == "absent" then return false end
        if not bytes then return nil end
        if not bytes:match("^%d%d?%d?\n$") or tonumber(bytes) > 255 then return nil end
        return true
    end
    return reaper.file_exists(worker_directory(id) .. separator .. "worker.exit")
end

function store.worker_exit_confirmed(id, owner)
    if not valid_worker_owner(id, owner) then return false, "Missing exact private worker owner." end
    local path = worker_directory(id)
    if fast_client and fast_client() then return fast_worker_exit_confirmed(id, owner) end
    if windows then return windows_cleanup_state(path, owner, false) end
    if worker_request(path, owner) then
        local exited, reason = worker_exit(path)
        if exited then return true end
        if not worker_cleanup_marker(path, owner) then return false, reason end
    elseif not worker_cleanup_marker(path, owner) then
        return false, "The worker request owner is contested."
    end
    return worker_lock_free(path)
end

function store.remove_worker_directory(id, owner, unlaunched)
    if not valid_worker_owner(id, owner) then return false, "Missing exact private worker owner." end
    local path = worker_directory(id)
    if fast_client and fast_client() then
        local result, state = fast_settle_worker("cleanup", id, owner, unlaunched)
        if state == "applied" or state == "absent" then return true end
        return false, state or "Private worker cleanup could not confirm the owner, files, exit and free lock."
    end
    if windows then
        if windows_cleanup_state(path, owner, true, unlaunched) then return true end
        return false, "Private worker cleanup could not confirm the owner, files, exit and free lock."
    end
    local limit = 4096
    local entries, state = preflight_cleanup(path, limit, known_worker_entry)
    if not entries then return state == "absent", state end
    if not next(entries) then
        local removed, reason = os.remove(path)
        return removed == true, reason
    end
    local request = entries["request.json"] and worker_request(path, owner, entries["request.json"])
    if entries["request.json"] and not request then return false, "The worker request owner is contested." end
    local marker_entry = entries["worker-cleanup.json"]
    local marker = marker_entry and worker_cleanup_marker(path, owner, marker_entry)
    if marker_entry and not marker then return false, "The worker cleanup owner is contested." end
    if unlaunched then
        if marker or entries[".worker.lock"] or entries["worker.exit"] or entries["worker.exit.part"]
            or entries["worker.pid"] or entries["worker.pid.part"] then
            return false, "The worker directory contains launch evidence."
        end
    elseif not marker then
        if not request then return false, "The worker request owner is contested." end
        local exited, reason = worker_exit(path, entries)
        if not exited then return false, reason end
        if not store.publish_control(path, "worker-cleanup.json",
            {protocol = 1, event = "cleanup_confirmed", owner = owner}) then
            return false, "Could not preserve the worker cleanup proof."
        end
        local updated, inventory_state = preflight_cleanup(path, limit, known_worker_entry)
        if not updated or not updated["worker-cleanup.json"] then return false, inventory_state end
        for name, entry in pairs(updated) do
            if name ~= "worker-cleanup.json" and (not entries[name] or entry.identity ~= entries[name].identity) then
                return false, "The private cleanup directory changed."
            end
        end
        for name in pairs(entries) do
            if not updated[name] then return false, "The private cleanup directory changed." end
        end
        entries = updated
    else
        local free, reason = worker_lock_free(path, entries[".worker.lock"])
        if not free then return false, reason end
    end
    return remove_preflighted(path, limit, entries,
        {["worker.exit"] = true, ["request.json"] = true, ["worker-cleanup.json"] = true})
end

local function trim(value)
    return (value:gsub("^%s+", ""):gsub("%s+$", ""))
end

local function numeric_pid(value)
    if type(value) == "number" then value = tostring(value) end
    if type(value) ~= "string" or not value:match("^%d+$") then return end
    local number = tonumber(value)
    if not number or number < 1 or number > 2147483647 then return end
    return tostring(math.tointeger(number))
end

-- /proc start ticks are stable for the lifetime of a process. Missing /proc
-- entries are concrete absence; permission or parse errors are unknown.
local function read_linux_process(pid)
    local path = pid == "self" and "/proc/self/stat" or ("/proc/" .. tostring(pid) .. "/stat")
    local file, _, code = io.open(path, "rb")
    if not file then
        if code == 2 then return nil, nil, "absent" end
        return nil, nil, "error"
    end
    local stat = file:read("*l")
    file:close()
    if not stat then return nil, nil, "error" end
    local owner, remaining = stat:match("^(%d+) %(.+%) (.+)$")
    if not owner then return nil, nil, "error" end
    local index = 3
    for field in remaining:gmatch("[^ ]+") do
        if index == 22 then return owner, field, "alive", remaining:sub(1, 1) end
        index = index + 1
    end
    return nil, nil, "error"
end

-- io.popen starts one shell. Its PPID is the Lua/REAPER process itself, so the
-- fixed builtin printf avoids nested shells and helper dependencies.
local function current_parent_pid()
    local pipe = io.popen("printf '%s' \"$PPID\"", "r")
    if not pipe then return nil end
    local value = pipe:read("*a")
    pipe:close()
    return numeric_pid(trim(value or ""))
end

-- Fixed BSD/GNU ps invocation. A live PID prints one stable lstart value. An
-- absent PID prints nothing. Any other output is an unknown identity, never a
-- false death result.
local function read_posix_process(pid)
    pid = numeric_pid(pid)
    if not pid then return nil, nil, "error" end
    local pipe = io.popen("LC_ALL=C TZ=UTC /bin/ps -p " .. pid .. " -o lstart= 2>&1", "r")
    if not pipe then return nil, nil, "error" end
    local output = trim(pipe:read("*a") or "")
    local ok, _, code = pipe:close()
    if output == "" then
        if ok == true or code == 0 or code == 1 then return nil, nil, "absent" end
        return nil, nil, "error"
    end
    if not output:match("^%a%a%a%s+%a%a%a%s+%d+%s+%d%d:%d%d:%d%d%s+%d%d%d%d$") then
        return nil, nil, "error"
    end
    return pid, output, "alive"
end

-- PowerShell is already required for private record metadata. Build scripts as
-- base64 so path, PID and quoting characters never pass through a command line.
local function known_process_start_kind(kind)
    if windows then return kind == "windows-creation-handle" end
    return kind == "linux-proc-start" or kind == "posix-ps-start"
end

local function valid_windows_start(value)
    if not value:match("^[1-9]%d*$") or #value > 19 then return false end
    local stamp = math.tointeger(tonumber(value))
    return stamp and stamp > 0 and stamp <= 2650467743999999999
end

local function parse_native_windows_identity(ok, output, expected_pid)
    if output == "absent" then return nil, nil, "absent" end
    if ok == true and type(output) == "string" then
        local state, measured, started, kind = output:match("^(%a+)\t(%d+)\t(%d+)\t([%w%-]+)$")
        measured = measured and numeric_pid(measured)
        if state == "alive" and kind == "windows-creation-handle" and measured
            and valid_windows_start(started) and (not expected_pid or measured == expected_pid) then
            return measured, started, "alive"
        end
    end
    return nil, nil, "error"
end

-- Windows process creation FILETIME (100 ns ticks since 1601) is stable across
-- PID reuse. Get-Process uses the same creation time as GetProcessTimes; a
-- missing process is ObjectNotFound, while access or query failures stay
-- unknown instead of becoming false death evidence.
local function read_windows_process(pid)
    pid = numeric_pid(pid)
    if not pid then return nil, nil, "error" end
    if type(reaper) == "table" and type(reaper.MCPReaper_ProcessIdentity) == "function" then
        local ok, output = reaper.MCPReaper_ProcessIdentity(tostring(pid))
        return parse_native_windows_identity(ok, output, pid)
    end
    local script = "$ErrorActionPreference = 'Stop'\n"
        .. "try {\n"
        .. "  $process = Get-Process -Id " .. pid .. " -ErrorAction Stop\n"
        .. "  [Console]::WriteLine('alive')\n"
        .. "  [Console]::Write($process.StartTime.ToUniversalTime().ToFileTimeUtc().ToString())\n"
        .. "} catch {\n"
        .. "  if ($_.CategoryInfo.Category.ToString() -eq 'ObjectNotFound') { [Console]::Write('absent') }\n"
        .. "  else { [Console]::Write('error') }\n"
        .. "}"
    local output = powershell_script(script)
    if output == "absent" then return nil, nil, "absent" end
    local started = output and output:match("^%s*alive%s+(%d+)%s*$")
    if not started then return nil, nil, "error" end
    return pid, started, "alive"
end

-- The hidden native launch makes REAPER the helper's direct parent. Retain
-- support for the cmd.exe wrapper used by standalone Lua fixtures.
local function read_windows_current()
    if type(reaper) == "table" and type(reaper.MCPReaper_ProcessIdentity) == "function" then
        local ok, output = reaper.MCPReaper_ProcessIdentity("self")
        return parse_native_windows_identity(ok, output, nil)
    end
    local script = "$ErrorActionPreference = 'Stop'\n" .. [=[
function Get-ParentProcessId([uint32]$targetId) {
  try {
    $row = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $targetId) -ErrorAction Stop
    if ($null -ne $row) { return [uint32]$row.ParentProcessId }
  } catch { }
  if (-not ('McpParentQuery' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class McpParentQuery {
  [StructLayout(LayoutKind.Sequential)]
  public struct Pbi {
    public IntPtr R1, Peb, R2, R3, Pid, ParentPid;
  }
  [DllImport("kernel32.dll", SetLastError = true)]
  public static extern IntPtr OpenProcess(uint access, bool inherit, uint pid);
  [DllImport("kernel32.dll")]
  public static extern bool CloseHandle(IntPtr h);
  [DllImport("ntdll.dll")]
  public static extern int NtQueryInformationProcess(IntPtr h, int infoClass, ref Pbi pbi, int len, out int ret);
  public static uint ParentId(uint pid) {
    IntPtr h = OpenProcess(0x1000u, false, pid);
    if (h == IntPtr.Zero) throw new System.ComponentModel.Win32Exception();
    try {
      Pbi pbi = new Pbi();
      int ret = 0;
      int st = NtQueryInformationProcess(h, 0, ref pbi, Marshal.SizeOf(typeof(Pbi)), out ret);
      if (st != 0) throw new InvalidOperationException("NtQueryInformationProcess:" + st);
      return (uint)pbi.ParentPid.ToInt64();
    } finally { CloseHandle(h); }
  }
}
'@
  }
  return [McpParentQuery]::ParentId($targetId)
}
try {
  $parentId = Get-ParentProcessId $PID
  $depth = 0
  $process = $null
  while ($depth -lt 4) {
    $process = Get-Process -Id $parentId -ErrorAction Stop
    if ($process.ProcessName -ne 'cmd') { break }
    $parentId = Get-ParentProcessId $parentId
    $process = $null
    $depth = $depth + 1
  }
  if ($null -eq $process) { $process = Get-Process -Id $parentId -ErrorAction Stop }
  [Console]::WriteLine($parentId.ToString())
  [Console]::Write($process.StartTime.ToUniversalTime().ToFileTimeUtc().ToString())
} catch { [Console]::Write('error') }
]=]
    local output = powershell_script(script)
    local pid, started
    if output then pid, started = output:match("^%s*(%d+)%s+(%d+)%s*$") end
    pid = pid and numeric_pid(pid)
    if not pid or not started then return nil, nil, "error" end
    return pid, started, "alive"
end

local process_identity_kind, pid, process_start
if windows then
    pid, process_start = read_windows_current()
    process_identity_kind = pid and process_start and "windows-creation-handle" or nil
else
    local proc_self = io.open("/proc/self/stat", "rb")
    if proc_self then
        proc_self:close()
        pid, process_start = read_linux_process("self")
        process_identity_kind = pid and process_start and "linux-proc-start" or nil
    else
        pid = current_parent_pid()
        local measured, started = read_posix_process(pid)
        pid, process_start = measured, started
        process_identity_kind = pid and process_start and "posix-ps-start" or nil
    end
end
store.process_start_kind = process_identity_kind
store.process_identity_kind = process_identity_kind
store.process_id = pid
store.process_start = process_start
if store._trace_event then store._trace_event("store_identity_done", process_identity_kind) end

function store.process_identity(process_id, kind)
    process_id = numeric_pid(process_id)
    if not process_id or not known_process_start_kind(kind) then
        return {kind = kind, process_id = process_id, state = "error"}
    end
    local measured, started, state
    if kind == "linux-proc-start" then
        measured, started, state = read_linux_process(process_id)
    elseif kind == "posix-ps-start" then
        measured, started, state = read_posix_process(process_id)
    else
        measured, started, state = read_windows_process(process_id)
    end
    return {kind = kind, process_id = process_id, process_start = started, state = state}
end

function store.process_alive(manifest)
    if not manifest or type(manifest.process_id) ~= "string"
        or not manifest.process_id:match("^%d+$")
        or type(manifest.process_start) ~= "string" then return end
    local kind = manifest.process_start_kind or manifest.process_identity_kind
    if not known_process_start_kind(kind) then return end
    if windows and not valid_windows_start(manifest.process_start) then return end
    if windows and manifest.process_id == tostring(pid) and manifest.process_start == process_start
        and kind == process_identity_kind and process_identity_kind == "windows-creation-handle" then
        -- The bridge currently executing this code is the exact manifest
        -- generation. Avoid a blocking PowerShell process probe in the steady
        -- metadata path; the native helper independently fences host death.
        return true
    end
    local measured = store.process_identity(manifest.process_id, kind)
    if measured.state == "absent" then return false end
    if measured.state ~= "alive" or not measured.process_start then return end
    return measured.process_start == manifest.process_start
end

function store.manifest(owner)
    local client = fast_client()
    if client then
        local value = fast_manifest(owner)
        if value or not fast_suspend then return value end
    end
    return read_current(manifest_path(owner))
end

function store.retired_generation_path(retired_session)
    check(is_id(retired_session), "Invalid retired bridge session ID.")
    return path_join(store.retired_generations_directory, retired_session .. ".json")
end

-- Owner-side proof that bridge-owned producer writes have stopped. This is not
-- arbitrary process-death authority: external worker locks remain required, and
-- the record is only written from the serialized shutdown path. Publication is
-- atomic-visible but carries no fsync/power-loss claim from Lua.
function store.retire_generation(reason)
    check(reason == "bridge_replaced" or reason == "shutdown", "Invalid generation retirement reason.")
    if store.publisher_drained and not store.publisher_drained() then return false end
    if not store.stop_capture_progress() then return false end
    local client = fast_client()
    if client then
        -- The native drain operation is the only writer of the canonical
        -- retirement proof. The scheduler must pass retire_generation_reason
        -- to drain; after an unretired drain this path reports the missing
        -- proof instead of pretending success.
        local proof = fast_local_json(store.retired_generation_path(session_id), 64 * 1024)
        return proof ~= nil and proof.writes_stopped == true
    end
    if not process_identity_kind or not pid or type(process_start) ~= "string" then return false end
    private_directory(store.retired_generations_directory)
    return publish(store.retired_generation_path(session_id), {
        version = 1,
        instance_id = instance_id,
        session_id = session_id,
        process_id = pid,
        process_start = process_start,
        process_start_kind = process_identity_kind,
        retired_unix_ms = os.time() * 1000,
        writes_stopped = true,
        reason = reason,
    }, nil, true)
end

-- True only for a matching authoritative retirement proof in the current
-- instance. Session difference and age are never accepted as substitutes.
function store.generation_retired(generation)
    if not json.is_object(generation) or not is_id(generation.session_id) then return false end
    local client = fast_client()
    local path = store.retired_generation_path(generation.session_id)
    local proof
    if client and (client.closed or client.drained) then
        proof = fast_local_json(path, 64 * 1024)
    else
        proof = read_current(path, 64 * 1024)
    end
    if not proof or proof.version ~= 1 or proof.instance_id ~= instance_id
        or proof.session_id ~= generation.session_id or proof.writes_stopped ~= true
        or (proof.reason ~= "bridge_replaced" and proof.reason ~= "shutdown")
        or type(proof.process_id) ~= "string" or type(proof.process_start) ~= "string"
        or not known_process_start_kind(proof.process_start_kind) then
        return false
    end
    if generation.process_id ~= nil and tostring(generation.process_id) ~= proof.process_id then return false end
    if generation.process_start ~= nil and generation.process_start ~= proof.process_start then return false end
    if generation.process_start_kind ~= nil and generation.process_start_kind ~= proof.process_start_kind then
        return false
    end
    return true
end

-- Only the request pump opts in, before its first disk heartbeat. A plain
-- store user (maintenance, tests) must never advertise an unserviced queue.
local request_queue
local function queue_command(script, ...)
    local command = "exec /usr/bin/perl -e " .. quote(script) .. " --"
    for _, arg in ipairs({...}) do command = command .. " " .. quote(arg) end
    return command
end

local function queue_helper(script, ...)
    local command = queue_command(script, ...)
    local ok, line = pcall(function()
        local pipe = io.popen(command, "r")
        if not pipe then return end
        local result = pipe:read("*l")
        if pipe:close() then return result end
    end)
    if ok then return line end
end

local function retire_queue(queue)
    -- Never unlink entries by a reused public name. Use the original inode
    -- and a directory handle for the guard, then check again before rmdir.
    queue_helper([=[
use strict;
use Fcntl qw(O_DIRECTORY O_NOFOLLOW O_RDONLY);
my ($path, $dev, $ino, $guard) = @ARGV;
sysopen(my $dir, $path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW) or exit 1;
my @held = stat($dir);
exit 1 unless @held && $held[0] eq $dev && $held[1] eq $ino && $held[4] == $>;
my $active = "/proc/self/fd/" . fileno($dir) . "/.active";
rmdir("$active/$guard") or exit 1;
rmdir($active) or exit 1;
my @named = lstat($path);
rmdir($path) if @named && -d _ && $named[0] eq $dev && $named[1] eq $ino;
]=], queue.path, queue.dev, queue.ino, queue.guard)
    if queue.handle then queue.handle:close() end
end

function store.open_request_queue()
    if process_identity_kind ~= "linux-proc-start" or not is_id(instance_id)
        or not is_id(session_id) or request_queue or (linux_pump and not linux_pump.drained) then return end
    linux_pump = {}
    if private_sync then return end
    local prefix = "/dev/shm/mcp-reaper-v1-" .. instance_id .. "-" .. session_id
    -- Bootstrap only. Never adopt a pre-existing directory.
    local create = [=[
use strict;
use Fcntl qw(O_DIRECTORY O_NOFOLLOW O_RDONLY);
my @parent = lstat("/dev/shm");
exit 1 unless @parent && -d _ && $parent[4] == 0 && ($parent[2] & 01000);
open(my $mounts, "<", "/proc/self/mounts") or exit 1;
exit 1 unless grep { m{^\S+ /dev/shm tmpfs } } <$mounts>;
my @spool = lstat($ARGV[0]);
exit 1 unless @spool && -d _ && $spool[4] == $> && !($spool[2] & 0077);
my $binding = "$spool[0]-$spool[1]";
open(my $random, "<", "/dev/urandom") or exit 1;
read($random, my $bytes, 16) == 16 or exit 1;
my $guard = unpack("H*", $bytes);
umask 077;
my $path = "$ARGV[1]-$binding";
mkdir($path, 0700) or exit 1;
sysopen(my $dir, $path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW) or exit 1;
my @held = stat($dir);
exit 1 unless @held && $held[4] == $> && ($held[2] & 07777) == 0700;
my $active = "/proc/self/fd/" . fileno($dir) . "/.active";
mkdir($active, 0700) or exit 1;
unless (mkdir("$active/$guard", 0700)) { rmdir($active); exit 1; }
print "$binding:$held[0]:$held[1]:$guard\n";
]=]
    local result = queue_helper(create, directory, prefix) or ""
    local binding, dev, ino, guard = result:match("^(%d+%-%d+):(%d+):(%d+):([a-f0-9]+)$")
    if not binding or #guard ~= 32 then return end
    local queue = {path = prefix .. "-" .. binding, binding = binding, dev = dev, ino = ino, guard = guard}
    -- Lua exposes no fileno. Keep the directory open and identify its unique
    -- descriptor once, before publishing the first advertisement.
    queue.handle = io.open(queue.path .. "/.", "rb")
    local fd = queue.handle and queue_helper([=[
use strict;
my ($pid, $path, $dev, $ino) = @ARGV;
my @named = lstat($path);
exit 1 unless @named && -d _ && $named[0] eq $dev && $named[1] eq $ino;
my $base = "/proc/$pid/fd";
opendir(my $fds, $base) or exit 1;
my @found;
while (defined(my $fd = readdir($fds))) {
    next unless $fd =~ /^\d+$/ && (readlink("$base/$fd") // "") eq $path;
    my @held = stat("$base/$fd");
    push @found, $fd if @held && $held[0] eq $dev && $held[1] eq $ino;
}
print "$found[0]\n" if @found == 1;
]=], pid, queue.path, dev, ino)
    if not fd or not fd:match("^%d+$") then retire_queue(queue); return end
    queue.pinned = "/proc/self/fd/" .. fd
    request_queue = queue
    return queue.pinned
end

function store.request_queue_current()
    local queue = request_queue
    if not queue or queue.lost or linux_pump.failed then return false end
    -- The unadvertised guard detects displacement, including between a
    -- claim and a deferred reply. Actual I/O always uses the pinned handle.
    local marker = "/.active/" .. queue.guard .. "/."
    for _, base in ipairs({queue.pinned, queue.path}) do
        local file = io.open(base .. marker, "rb")
        if not file then queue.lost = true; return false end
        file:close()
    end
    return true
end

function store.close_request_queue()
    if not request_queue then return end
    if not store.publisher_drained() and not store.heartbeat(true) then return false end
    if not store.publisher_drained() then return false end
    -- The empty guard prevents clients from removing a live queue. If
    -- outstanding files keep it nonempty, their owners retry rmdir on drop.
    local queue = request_queue
    request_queue = nil
    retire_queue(queue)
end

local function manifest_value(stopping)
    return {
        instance_id = instance_id, session_id = session_id, spool_directory = directory,
        request_transport = not stopping and request_queue and "linux-shm-v1" or nil,
        request_queue_dev = not stopping and request_queue and not request_queue.lost and request_queue.dev or nil,
        request_queue_ino = not stopping and request_queue and not request_queue.lost and request_queue.ino or nil,
        heartbeat_unix_ms = stopping and 0 or os.time() * 1000, reaper_version = reaper.GetAppVersion(),
        bridge_version = store.bridge_version, artifact_worker_protocol = store.artifact_worker_protocol,
        process_id = pid, process_start = process_start, process_start_kind = process_identity_kind,
    }
end

-- The first disk publication is acknowledged before the pump starts serving.
-- Heartbeat observations and one capture mailbox live in the pinned tmpfs
-- guard. Closing the control pipe joins the writer, including its final stop.
local linux_mirror = [=[
use strict;
use Fcntl qw(:DEFAULT :flock O_DIRECTORY O_NOFOLLOW);
use IO::Poll qw(POLLERR POLLHUP);
use POSIX ();
use Time::HiRes ();
my ($host, $spool, $manifest, $initial, $stopped, $lost_template, $path, $binding, $dev, $ino, $guard) = @ARGV;
my $supervisor = $$;
my $progress_pid;
my ($registered, $confirmed);
$| = 1;
exit 1 unless getppid() == $host;
umask 077;
# A persistent child must not keep REAPER's other files or pipes alive.
opendir(my $fds, "/proc/self/fd") or exit 1;
my @fds = grep { /^\d+$/ && $_ > 2 && $_ != fileno($fds) } readdir($fds);
closedir($fds);
POSIX::close($_) for @fds;
sysopen(my $lock, $spool, O_RDONLY | O_DIRECTORY | O_NOFOLLOW) or exit 1;
my @disk = stat($lock);
exit 1 unless @disk && $disk[4] == $> && !($disk[2] & 0077);
my ($queue, $active, $private, $tick, $base, $slot, $published);
sub same {
    my ($handle, $name) = @_;
    my @a = stat($handle);
    my @b = lstat($name);
    return undef unless @a && @b;
    return $a[0] == $b[0] && $a[1] == $b[1];
}
sub pinned { return "/proc/self/fd/" . fileno($_[0]); }
my $capture;
if (defined $path) {
    exit 1 unless "$disk[0]-$disk[1]" eq $binding && $guard =~ /^[a-f0-9]{32}$/;
    sysopen($queue, $path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW) or exit 1;
    my @q = stat($queue);
    exit 1 unless @q && $q[0] eq $dev && $q[1] eq $ino && $q[4] == $> && ($q[2] & 07777) == 0700;
    $base = pinned($queue) . "/.active";
    sysopen($active, $base, O_RDONLY | O_DIRECTORY | O_NOFOLLOW) or exit 1;
    $slot = pinned($active) . "/$guard";
    sysopen($private, $slot, O_RDONLY | O_DIRECTORY | O_NOFOLLOW) or exit 1;
    sysopen($tick, pinned($private) . "/tick", O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW, 0600) or exit 1;
    syswrite($tick, $guard) == 32 or exit 1;
    sysopen($capture, pinned($private) . "/capture", O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW, 0600) or exit 1;
    syswrite($capture, $guard . "-") == 33 or exit 1;
}
sub cleanup {
    return unless $tick;
    my $name = pinned($private) . "/tick";
    unlink($name) if same($tick, $name);
    my $mail = pinned($private) . "/capture";
    unlink($mail) if $capture && same($capture, $mail);
    rmdir($slot) if same($private, $slot);
    rmdir($base) if same($active, $base);
    rmdir($path) if same($queue, $path);
}
$SIG{CHLD} = "DEFAULT";
$SIG{PIPE} = "IGNORE";
my $ending;
$SIG{TERM} = $SIG{HUP} = $SIG{INT} = sub { $ending = 1 };
sub join_progress {
    return 1 unless $progress_pid;
    kill "TERM", $progress_pid;
    my $done;
    do { $done = waitpid($progress_pid, 0) } while $done == -1 && $!{EINTR};
    my $ok = $done == $progress_pid && $? == 0;
    $progress_pid = undef;
    return $ok;
}
END {
    if ($$ == $supervisor) {
        my $status = $?;
        join_progress();
        cleanup();
        # EOF alone is ambiguous. Permit a disk bootstrap only when we
        # know this child never replaced the manifest.
        print "unpublished\n" unless $registered;
        # pclose success is the Lua stop acknowledgement. An early exit,
        # even with status zero, is never a successful drain.
        $? = $confirmed ? $status : 1;
    }
}
my $poll = IO::Poll->new();
$poll->mask(\*STDOUT => POLLERR | POLLHUP);
sub closed {
    return 1 if $ending || getppid() != $host;
    $poll->poll($_[0]);
    return $ending || $poll->events(\*STDOUT) || getppid() != $host;
}
sub observation {
    sysseek($tick, 32, 0) or return "";
    return "" unless sysread($tick, my $s, 64) == 64;
    return $s =~ /^(\d{13}:[01]:[0-9a-f]{16})\1\z/ ? $1 : "";
}
sub fresh {
    my $age = Time::HiRes::time() * 1000 - $_[0];
    return $age >= -5000 && $age < 10000;
}
sub still_current {
    my ($stamp, $sample) = @_;
    return 0 unless fresh($stamp) && !closed(0);
    if ($sample) {
        # A newer tick with the same routing is allowed to queue behind a
        # slow commit. Requiring byte equality here can starve discovery.
        my $now = observation();
        return 0 unless $now && substr($now, 0, 13) ne "0000000000000"
            && substr($now, 14, 1) eq substr($sample, 14, 1);
        return 1 if substr($sample, 14, 1) eq "1";
    }
    return !$queue || (same($queue, $path) && same($active, $base) && same($private, $slot));
}
# The previous open inode is a generation token. Every bootstrap takes
# the same lock, even a disk-only successor. Never reacquire a lost token.
my ($generation) = $initial =~ /"session_id":"([a-f0-9]{32})"/;
sub manifest_owner {
    return "owned" unless $published;
    my $matches = same($published, $manifest);
    return "unknown" unless defined $matches;
    return "owned" if $matches;
    # A missing, unreadable or malformed manifest is not evidence that
    # another session took over. Verify the replacement under the lock.
    require JSON::PP;
    my ($replacement, $file) = read_record($manifest);
    my ($owner) = $spool =~ m{/([0-9a-f]{32})\z};
    return "unknown" unless $replacement && $owner && $generation
        && $replacement->{instance_id} eq $owner && $replacement->{spool_directory} eq $spool
        && $replacement->{session_id} =~ /^[0-9a-f]{32}\z/ && $replacement->{session_id} ne $generation
        && $replacement->{heartbeat_unix_ms} =~ /^\d+\z/ && same($file, $manifest);
    return "retired";
}
sub publish {
    my ($bytes, $stamp, $sample) = @_;
    # Only bootstrap and stop change generation. Within a generation the
    # heartbeat and job journal have independent single writers.
    flock($lock, $sample ? LOCK_SH : LOCK_EX) or die "manifest lock";
    my $owner = manifest_owner();
    if ($owner ne "owned") {
        flock($lock, LOCK_UN) or die "manifest unlock";
        die "manifest verification" unless $owner eq "retired";
        return "retired";
    }
    my $tmp = "$manifest.$$.tmp";
    sysopen(my $out, $tmp, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600) or die "manifest create";
    my $token;
    my $ok = sysopen($token, $tmp, O_RDONLY | O_NOFOLLOW) && same($out, $tmp);
    $ok = $ok && syswrite($out, $bytes) == length($bytes);
    $ok = close($out) && $ok;
    my $result = "skipped";
    $owner = manifest_owner();
    $ok = $ok && same($token, $tmp) && $owner ne "unknown";
    if ($ok && $owner eq "retired") {
        $result = "retired";
    } elsif ($ok && (!$stamp || still_current($stamp, $sample))) {
        $ok = rename($tmp, $manifest);
        if ($ok) { $registered = 1; $published = $token; $result = "written"; }
    }
    unlink($tmp) if $result ne "written" && $token && same($token, $tmp);
    flock($lock, LOCK_UN) or die "manifest unlock";
    die "manifest write" unless $ok;
    return $result;
}
# Only the sender changes the slot to R, after the entire frame is present.
# Recheck under the generation lock so revocation followed by a lock barrier
# also fences a reader which saw R before a synchronous journal transition.
sub requested {
    sysseek($capture, 32, 0) or return 0;
    my $flag;
    return sysread($capture, $flag, 1) == 1 && $flag eq "R";
}
sub read_record {
    my ($path) = @_;
    sysopen(my $file, $path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW) or return;
    my @meta = stat($file);
    return unless @meta && -f _ && $meta[4] == $> && !($meta[2] & 0077)
        && $meta[3] == 1 && $meta[7] <= 2097152;
    my $count = sysread($file, my $data, $meta[7] + 1);
    return unless defined $count && $count == $meta[7];
    my $record = eval { JSON::PP::decode_json($data) };
    return unless ref($record) eq "HASH";
    return ($record, $file);
}
my $capture_host = $host;
sub capture_owner_alive {
    # The progress child can still have a live supervisor after REAPER
    # exits. Recheck the supervisor's parent inside the generation lock,
    # even if another child inherited the control pipe's read end.
    open(my $stat, "<", "/proc/$supervisor/stat") or return 0;
    local $/;
    my $info = <$stat>;
    return $info =~ /^\d+ \(.*\) \S+ (\d+) /s && $1 == $capture_host;
}
sub write_progress {
    return 0 if closed(0) || !$generation || !capture_owner_alive();
    return 0 unless sysread($capture, my $header, 56) == 56;
    my ($seq, $key, $size) = $header =~ /^([0-9a-f]{16})([0-9a-f]{32})(\d{8})\z/;
    return 0 unless $key && $size && $size <= 2097152;
    return 0 unless sysread($capture, my $bytes, $size) == $size;
    my ($owner) = $spool =~ m{/([0-9a-f]{32})\z};
    return 0 unless $owner;
    sysopen(my $jobs, pinned($lock) . "/jobs", O_RDONLY | O_DIRECTORY | O_NOFOLLOW) or return 0;
    my @j = stat($jobs);
    return 0 unless @j && $j[4] == $> && !($j[2] & 0077);
    my $job = pinned($jobs) . "/$owner-$key.json";
    # The heartbeat inode can change under a shared lock, its session cannot.
    my ($live) = read_record($manifest);
    return 0 unless $live && $live->{instance_id} eq $owner
        && $live->{session_id} eq $generation && $live->{heartbeat_unix_ms};
    my ($prior, $prior_file) = read_record($job);
    my $next = eval { JSON::PP::decode_json($bytes) };
    for my $record ($prior, $next) {
        return 0 unless ref($record) eq "HASH" && $record->{job_id} eq "$owner-$key"
            && $record->{session_id} eq $generation && $record->{instance_id} eq $owner
            && $record->{state} eq "running" && $record->{durability} eq "atomic_unsynced";
    }
    return 0 unless $next->{project_id} eq $prior->{project_id}
        && $next->{persistence_phase} eq "running"
        && $next->{progress} > ($prior->{progress} // 0) && $next->{progress} <= 1
        && $next->{message} eq ($next->{progress} == 1
            ? "Waiting for the final analysis blocks" : "Capturing pre-FX audio");
    my $tmp = "$job.$$.tmp";
    sysopen(my $out, $tmp, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600) or return 0;
    my $token;
    my $ok = sysopen($token, $tmp, O_RDONLY | O_NOFOLLOW) && same($out, $tmp);
    $ok = $ok && syswrite($out, $bytes) == length($bytes);
    $ok = close($out) && $ok;
    # Shutdown/recovery serializes only with the final job commit. The
    # generation lock also covers heartbeats and can be held by a slow
    # manifest write. Never require that lock for a progress barrier.
    $ok = $ok && flock($jobs, LOCK_SH);
    my $current;
    return "+$seq$key" if $ok && same($token, $tmp) && same($prior_file, $job)
        && !closed(0) && capture_owner_alive() && requested()
        && sysread($capture, $current, 56) == 56 && $current eq $header && rename($tmp, $job);
    unlink($tmp) if $token && same($token, $tmp);
    return 0;
}
sub capture_progress {
    unless (requested()) {
        # A malformed reply needs a fresh fence. Only this process writes
        # replies, so reaching this point proves all prior renames finished.
        sysseek($capture, 32, 0) or return;
        my $fence;
        if (sysread($capture, $fence, 49) == 49 && $fence =~ /^C([0-9a-f]{48})\z/) {
            my $reply = "X$1";
            sysseek($capture, 32, 0) && syswrite($capture, $reply) == 49 or die "progress fence";
        }
        return;
    }
    flock($lock, LOCK_SH) or die "progress lock";
    if (requested()) {
        my $reply = write_progress() || "-";
        sysseek($capture, 32, 0) && syswrite($capture, $reply) == length($reply) or die "progress ack";
    }
    flock($lock, LOCK_UN) or die "progress unlock";
}
sub check_progress_child {
    my $done;
    do { $done = waitpid($progress_pid, POSIX::WNOHANG()) } while $done == -1 && $!{EINTR};
    return if $done == 0;
    $progress_pid = undef;
    die "capture publisher exited";
}
if ($tick) {
    # A PID is not evidence that the worker has its own lock description
    # and decoder. EOF before acknowledgement is a pre-registration failure.
    pipe(my $ready_read, my $ready_write) or die "progress pipe";
    $progress_pid = fork();
    die "progress fork" unless defined $progress_pid;
    if (!$progress_pid) {
        close($ready_read);
        # fork shares open file descriptions, including flock ownership.
        # Open the pinned directory afresh before taking any worker lock.
        sysopen(my $independent, pinned($lock), O_RDONLY | O_DIRECTORY) or exit 1;
        $lock = $independent;
        $published = undef;
        $host = $supervisor;
        require JSON::PP;
        exit 1 if $ending || getppid() != $supervisor;
        syswrite($ready_write, "1") == 1 or exit 1;
        close($ready_write);
        while (!$ending && getppid() == $supervisor) {
            select undef, undef, undef, 0.025;
            capture_progress() unless $ending;
        }
        exit 0;
    }
    close($ready_write);
    my $ack;
    exit 1 unless sysread($ready_read, $ack, 1) == 1 && $ack eq "1";
    close($ready_read);
    check_progress_child();
}
my ($first) = $initial =~ /"heartbeat_unix_ms":(\d+)/;
exit 1 unless $first && $generation && publish($initial, $first) eq "written";
check_progress_child();
print "ready $$ $progress_pid\n";
my $last = "";
while (!closed(0.05)) {
    check_progress_child();
    my $sample = observation();
    last if $sample eq "0000000000000:0:0000000000000000";
    next if !$sample || $sample eq $last;
    my ($stamp, $lost, $sequence) = split /:/, $sample;
    unless (fresh($stamp)) { $last = $sample; next; }
    my $bytes = $lost ? $lost_template : $initial;
    $bytes =~ s/"heartbeat_unix_ms":\d+/"heartbeat_unix_ms":$stamp/;
    my $result = publish($bytes, $stamp, $sample);
    last if $result eq "retired";
    if ($result eq "written") {
        # Acknowledge only an actual atomic replacement. Coalesced samples
        # never acquire an acknowledgement of their own.
        my $ack = "$sequence:$stamp";
        sysseek($tick, 96, 0) && syswrite($tick, $ack) == 30 or die "heartbeat ack";
        $last = $sample;
    }
}
my $drained = join_progress();
my $stop = publish($stopped, 0);
$confirmed = $drained && ($stop eq "written" || $stop eq "retired");
exit($confirmed ? 0 : 1);
]=]

-- The slot has a 32-byte session guard, a one-byte ownership flag, then
-- sequence, job suffix, length and JSON. Only the mirror can acknowledge R.
local capture_slot, capture_pending, capture_stopped, yield_once
local capture_sequence = 0

local function publisher_alive(pump)
    if not pump or not pump.mirror then return true end
    if pump.failed or not pump.pipe then return false end
    for index, child in ipairs(pump.children) do
        local id, start, _, state = read_linux_process(child.pid)
        if id ~= child.pid or start ~= child.start or state == "Z" or state == "X" then
            pump.failed = true
            pump.failure_reason = "publisher_exited"
            pump.failed_child = index == 1 and "supervisor" or "progress"
            pump.failed_child_pid = child.pid
            pump.failed_child_state = state or "absent"
            return false
        end
    end
    return true
end

local function progress_barrier(owner)
    return queue_helper([=[
use strict;
use Fcntl qw(:DEFAULT :flock O_DIRECTORY O_NOFOLLOW);
sysopen(my $dir, $ARGV[0], O_RDONLY | O_DIRECTORY | O_NOFOLLOW) or exit 1;
sysopen(my $jobs, "/proc/self/fd/" . fileno($dir) . "/jobs",
    O_RDONLY | O_DIRECTORY | O_NOFOLLOW) or exit 1;
my @j = stat($jobs);
exit 1 unless @j && $j[4] == $> && !($j[2] & 0077);
flock($jobs, LOCK_EX) or exit 1;
print "joined\n";
]=], path_join(instances, owner)) == "joined"
end

function store.poll_capture_progress(ticket)
    if not capture_pending or ticket ~= capture_pending.ticket then return false end
    local reply = capture_slot:seek("set", 32) and capture_slot:read(1 + #ticket)
    -- Elapsed time cannot tell a stalled disk from a failed writer. Wait
    -- cooperatively until the slot changes or a synchronous transition fences it.
    if not capture_pending.revoked and reply == "+" .. ticket then
        -- The owner polls just before its own next yield. Give the other
        -- capture one turn to submit, without reserving a slot for a job
        -- which may already have stopped.
        yield_once = capture_pending.contended and capture_pending.id or nil
        capture_pending = nil
        return ticket
    end
    if reply == (capture_pending.revoked and "X" or "-") .. ticket then
        capture_pending = nil
        return false
    end
    -- Loss of the supervisor alone does not fence its child. Only confirmed
    -- exit of the exact progress process makes the mailbox safe to abandon.
    if not publisher_alive(linux_pump) then
        local child = linux_pump.children and linux_pump.children[2]
        if child then
            local id, start, status, state = read_linux_process(child.pid)
            if status == "absent" or (id == child.pid and
                (start ~= child.start or state == "Z" or state == "X")) then
                capture_pending = nil
                return false
            end
        end
    end
    if reply ~= (capture_pending.revoked and "C" or "R") .. ticket then
        capture_pending.revoked = true
        if capture_slot:seek("set", 32) then capture_slot:write("C" .. ticket) end
    end
    return nil
end

function store.stop_capture_progress()
    capture_stopped = true
    -- Shutdown has no future maintenance turn. Only here may the live owner
    -- revoke a request and synchronously join an in-flight rename.
    if capture_pending and store.poll_capture_progress(capture_pending.ticket) == nil then
        -- Never synthesize a negative acknowledgement. If the lock helper
        -- fails, a later retry still needs an X reply or a successful join.
        capture_pending.revoked = true
        if not capture_slot:seek("set", 32) or not capture_slot:write("C" .. capture_pending.ticket)
            or not progress_barrier(instance_id) then return false end
        capture_pending = nil
    end
    if capture_slot then capture_slot:close(); capture_slot = nil end
    return true
end

function store.submit_capture_progress(record)
    if not linux_pump or not linux_pump.pipe or linux_pump.stopped or capture_stopped
        or private_sync or not request_queue or request_queue.lost
        or record.instance_id ~= instance_id or job_owner(record.job_id) ~= instance_id
        or record.session_id ~= session_id or record.state ~= "running"
        or record.durability ~= "atomic_unsynced" or record.persistence_phase ~= "running"
        or type(record.progress) ~= "number" or record.progress <= 0 or record.progress > 1
        or record.message ~= (record.progress == 1 and "Waiting for the final analysis blocks"
            or "Capturing pre-FX audio") then return end
    if not publisher_alive(linux_pump) then return end
    if capture_pending then
        if capture_pending.id ~= record.job_id then capture_pending.contended = true end
        return nil, "busy"
    end
    local skip = yield_once == record.job_id
    yield_once = nil
    if skip then return nil, "busy" end
    local source = json.encode(record)
    if #source > max_record_bytes then return end
    if not capture_slot then
        local queue = request_queue
        local file = io.open(queue.pinned .. "/.active/" .. queue.guard .. "/capture", "r+b")
        if not file then return end
        if not file:setvbuf("no") or file:read(33) ~= queue.guard .. "-" then file:close(); return end
        capture_slot = file
    end
    capture_sequence = capture_sequence + 1
    local ticket = string.format("%016x", capture_sequence) .. record.job_id:sub(34)
    -- Invalidate the previous acknowledgement before changing its ticket.
    -- A failed final R write must never pair an old '+' with the new frame.
    if not capture_slot:seek("set", 32)
        or not capture_slot:write("-" .. ticket .. string.format("%08d", #source) .. source) then return end
    capture_pending = {ticket = ticket, id = record.job_id}
    if capture_slot:seek("set", 32) and capture_slot:write("R") then return ticket end
end

function store.publisher_drained()
    return not linux_pump or (not linux_pump.started and not linux_pump.failed) or linux_pump.drained == true
end

-- The normal private publisher invokes the trusted Lua sync callback on
-- a private staging file. Only the final rename needs the generation lock.
local function disk_heartbeat(pump, stopping)
    if pump.stopped then return stopping and pump.drained == true end
    if pump.failed then return false end
    if stopping and not pump.started then pump.stopped, pump.drained = true, true; return true end
    local path = manifest_path(instance_id)
    local stage = path .. "." .. session_id .. ".stage"
    local value = manifest_value(stopping)
    local ok = publish_reserved(manifests, instances, stage, value)
    if ok == nil then ok = publish(stage, value, nil, true) end
    if not ok then return false end
    local result = queue_helper([=[
use strict;
use Fcntl qw(:DEFAULT :flock O_DIRECTORY O_NOFOLLOW);
use Time::HiRes ();
my ($dir, $file, $stage, $session, $initial, $stamp) = @ARGV;
sysopen(my $lock, $dir, O_RDONLY | O_DIRECTORY | O_NOFOLLOW) or exit 1;
my @owned = stat($lock);
exit 1 unless @owned && $owned[4] == $> && !($owned[2] & 0077);
flock($lock, LOCK_EX) or exit 1;
unless ($initial) {
    sysopen(my $current, $file, O_RDONLY | O_NOFOLLOW | O_NONBLOCK) or exit 1;
    my @meta = stat($current);
    exit 1 unless @meta && -f _ && $meta[4] == $> && !($meta[2] & 0077)
        && $meta[3] == 1 && $meta[7] <= 2097152;
    my $count = sysread($current, my $bytes, $meta[7] + 1);
    exit 1 unless defined $count && $count == $meta[7];
    require JSON::PP;
    my $record = eval { JSON::PP::decode_json($bytes) };
    my ($owner) = $dir =~ m{/([0-9a-f]{32})\z};
    exit 1 unless ref($record) eq "HASH" && $owner && $record->{instance_id} eq $owner
        && $record->{spool_directory} eq $dir && $record->{session_id} =~ /^[0-9a-f]{32}\z/
        && $record->{heartbeat_unix_ms} =~ /^\d+\z/;
    if ($record->{session_id} ne $session) { print "retired\n"; exit 0; }
    exit 1 unless $record->{heartbeat_unix_ms} > 0;
}
my $age = Time::HiRes::time() * 1000 - $stamp;
exit 1 if $stamp && ($age < -5000 || $age >= 10000);
rename($stage, $file) or exit 1;
print "written\n";
]=], directory, path, stage, session_id, pump.started and "0" or "1", tostring(value.heartbeat_unix_ms))
    if result ~= "written" then os.remove(stage) end
    if result ~= "written" and result ~= "retired" then
        pump.failed = true
        pump.failure_reason = "disk_heartbeat_failed"
        return false
    end
    pump.started = true
    if stopping or result == "retired" then
        discard_slots(manifests)
        discard_slots(progress_files)
        pump.stopped, pump.drained = true, true
    end
    return stopping or result == "written"
end

local function use_disk(pump)
    if request_queue then
        local queue = request_queue
        request_queue = nil
        retire_queue(queue)
    end
    pump.disk = true
    return disk_heartbeat(pump, false)
end

local function pump_heartbeat(stopping)
    local pump, queue = linux_pump, request_queue
    if pump.disk then return disk_heartbeat(pump, stopping) end
    if pump.stopped then return stopping and pump.drained == true end
    if stopping then
        pump.stopped = true
        if not pump.started then pump.drained = true; return true end
        if not pump.pipe then return nil end
        if pump.tick then
            -- A spawned process may have inherited the pipe's read end.
            if pump.tick:seek("set", 32) then pump.tick:write(("0000000000000:0:0000000000000000"):rep(2)) end
            pump.tick:close()
        end
        local pipe = pump.pipe
        pump.pipe = nil
        local ok = pipe:close()
        discard_slots(progress_files)
        pump.drained = ok == true
        return pump.drained
    end
    if pump.failed then return false end
    if not pump.started then
        if not queue or private_sync then return use_disk(pump) end
        local value = manifest_value(false)
        local initial = json.encode(value)
        value.request_queue_dev, value.request_queue_ino = nil, nil
        if #initial > max_record_bytes then return false end
        local command = queue_command(linux_mirror, pid, directory, manifest_path(instance_id),
            initial, json.encode(manifest_value(true)), json.encode(value))
        for _, arg in ipairs({queue.path, queue.binding, queue.dev, queue.ino, queue.guard}) do
            command = command .. " " .. quote(arg)
        end
        local pipe = io.popen(command, "r")
        if not pipe then return use_disk(pump) end
        local line = pipe:read("*l") or ""
        if line == "unpublished" then pipe:close(); return use_disk(pump) end
        pump.started, pump.mirror, pump.pipe, pump.children = true, true, pipe, {}
        local supervisor, progress = line:match("^ready (%d+) (%d+)$")
        if not supervisor then
            pump.failed = true
            pump.failure_reason = "bootstrap_failed"
            return false
        end
        for _, child in ipairs({supervisor, progress}) do
            local id, start = read_linux_process(child)
            if not id then
                pump.failed = true
                pump.failure_reason = "bootstrap_failed"
                return false
            end
            pump.children[#pump.children + 1] = {pid = id, start = start}
        end
        pump.tick = io.open(queue.pinned .. "/.active/" .. queue.guard .. "/tick", "r+b")
        if pump.tick and pump.tick:setvbuf("no") and pump.tick:read(32) == queue.guard then
            pump.bootstrap_stamp = value.heartbeat_unix_ms
            return publisher_alive(pump)
        end
        if pump.tick then pump.tick:close(); pump.tick = nil end
        pump.failed = true
        pump.failure_reason = "bootstrap_failed"
        return false
    end
    if not publisher_alive(pump) then return false end
    -- One unbuffered tmpfs write. A torn sample cannot pass the mirror's
    -- duplicate check. Never await a disk reservation on this path.
    if not pump.tick then
        pump.last_write_error = "tick_write_failed"
        return false
    end
    pump.sequence = (pump.sequence or 0) + 1
    local sample = string.format("%013d:%d:%016x", os.time() * 1000, queue.lost and 1 or 0, pump.sequence)
    if pump.tick:seek("set", 32) ~= 32 or not pump.tick:write(sample .. sample) then
        pump.last_write_error = "tick_write_failed"
        return false
    end
    pump.last_write_error = nil
    return true, pump.sequence
end

function store.last_mirrored_heartbeat()
    local pump = linux_pump
    if not pump or not pump.pipe or not pump.tick or not pump.tick:seek("set", 96) then return end
    local ack = pump.tick:read(30)
    if ack and #ack == 30 then
        local sequence, stamp = ack:match("^(%x+):(%d+)$")
        if sequence and #sequence == 16 then return tonumber(sequence, 16), tonumber(stamp) end
    end
end

-- A live process can still be stalled on disk. Keep offering fresh
-- observations while claims are paused so it can recover without a restart.
function store.publisher_status()
    local pump = linux_pump
    if not pump then
        return {available = true, mode = "direct", publisher_exited = false}
    end
    if not pump.mirror then
        return {
            available = true,
            mode = pump.disk and "disk" or "direct",
            publisher_exited = false,
            reason = pump.failed and (pump.failure_reason or "disk_heartbeat_failed") or nil,
        }
    end
    local seq, observed = store.last_mirrored_heartbeat()
    local reference = observed or pump.bootstrap_stamp
    local ack_source = observed and "mirrored" or (pump.bootstrap_stamp and "bootstrap" or nil)
    local ack_age_ms = reference and (os.time() * 1000 - reference) or nil
    if pump.failed or not pump.pipe then
        local exited = pump.failure_reason == "publisher_exited" or pump.failed_child ~= nil or not pump.pipe
        return {
            available = false,
            mode = "mirror",
            publisher_exited = exited,
            reason = pump.failure_reason or (not pump.pipe and "publisher_exited" or "publisher_failed"),
            exited_child = pump.failed_child,
            exited_child_pid = pump.failed_child_pid,
            exited_child_state = pump.failed_child_state,
            ack_sequence = seq,
            ack_timestamp_ms = observed,
            ack_age_ms = ack_age_ms,
            ack_source = ack_source,
        }
    end
    if not pump.bootstrap_stamp then
        return {
            available = false,
            mode = "mirror",
            publisher_exited = false,
            reason = "bootstrap_incomplete",
            ack_sequence = seq,
            ack_timestamp_ms = observed,
            ack_age_ms = ack_age_ms,
            ack_source = ack_source,
        }
    end
    local age = ack_age_ms
    local available, reason = true, nil
    if age < -5000 then
        available, reason = false, "ack_clock_skew"
    elseif age >= 10000 then
        available, reason = false, "ack_stale"
    end
    return {
        available = available,
        mode = "mirror",
        publisher_exited = false,
        reason = reason,
        last_write_error = pump.last_write_error,
        ack_sequence = seq,
        ack_timestamp_ms = observed,
        ack_age_ms = age,
        ack_source = ack_source,
    }
end

function store.publisher_available()
    return store.publisher_status().available
end

local function bootstrap_manifest(stopping)
    -- The native tick operation updates an existing bound manifest; it never
    -- creates one. Bootstrap exactly once through the old private publisher
    -- before the first native tick can succeed.
    local mark = fast_suspend
    fast_suspend = true
    local ok = publish(manifest_path(instance_id), manifest_value(stopping), nil, true)
    fast_suspend = mark
    return ok
end

function store.heartbeat(stopping, force)
    if stopping and not store.stop_capture_progress() then return false end
    if linux_pump then
        local result, sequence = pump_heartbeat(stopping)
        if result ~= nil then return result, sequence end
    end
    local client = fast_client()
    if client then
        -- One bounded direct read of the derived manifest path decides whether
        -- the initial/previous generation needs a one-time bootstrap. Steady
        -- heartbeats are pure native ticks and never yield in the scheduler.
        local current = fast_local_json(manifest_path(instance_id), 65536)
        if not current or current.session_id ~= session_id
            or current.process_id ~= tostring(pid) or current.process_start ~= process_start then
            if not bootstrap_manifest(stopping) then return false end
        end
        local ok, accepted = pcall(fast_heartbeat, stopping, force)
        if not ok then store.last_fast_error = tostring(accepted); return false end
        if accepted == false or accepted == nil then return false end
        local ticket = client.pending_tick
        if ticket and ticket.error then
            store.last_fast_error = type(ticket.error) == "table" and ticket.error.message
                or tostring(ticket.error)
            return false
        end
        return true
    end
    if stopping then
        discard_slots(manifests)
        discard_slots(progress_files)
        local current = read_current(manifest_path(instance_id))
        if not current or current.session_id ~= session_id then return true end
    elseif not windows then
        -- Reap a completed progress reservation even after capture stops.
        collect(progress_files)
        local ok = publish_reserved(manifests, instances, manifest_path(instance_id), manifest_value(false))
        if ok ~= nil then return ok end
    end
    return publish(manifest_path(instance_id), manifest_value(stopping), nil, true)
end

local terminal = {completed = true, failed = true, cancelled = true, expired = true, lost = true}
store.terminal = terminal
local active = {queued = true, running = true, cancelling = true}
local uncertain = {unreachable = true}

local function persist_terminal_inference(record, state, message)
    record.state, record.error = state, message
    record.updated_unix_ms = os.time() * 1000
    record.persistence_phase = "terminal_inferred"
    local ok = store.write_job(record)
    if not ok then record.recovery_write_failed = true end
end

function store.read_job(id, verified)
    local owner = job_owner(id)
    check(owner, "Invalid Lua job ID.")
    local path = job_path(owner, id)
    local record, read_state
    if verified then
        record, read_state = store.read_private_record(path)
        if windows and read_state == "absent" then record = store.read_private_record(path .. ".previous") end
    else
        record = read_current(path)
    end
    if not record or record.instance_id ~= owner or record.job_id ~= id or not is_id(record.session_id)
        or not is_id(record.project_id)
        or not (terminal[record.state] or active[record.state] or uncertain[record.state])
        or type(record.log) ~= "string" or type(record.log_truncated) ~= "boolean"
        or type(record.created_unix_ms) ~= "number" or record.wire_version ~= 1
        or (record.deadline_unix_ms ~= nil and type(record.deadline_unix_ms) ~= "number")
        or (record.updated_unix_ms ~= nil and type(record.updated_unix_ms) ~= "number")
        or not valid_artifact_producer(record.artifact_producer) then return end
    if not terminal[record.state] then
        local now = os.time() * 1000
        local token = record.render_transaction
        if type(token) == "string" and #token <= 64 and token:match("^mcp%-render%-%x+$") then
            local directory = path_join(path_join(instances, owner), token .. ".transaction")
            local settlement = read_bytes(path_join(directory, "status"), 4096)
            local binding = table.concat({"version=2", "token=" .. token, "instance_id=" .. owner,
                "session_id=" .. record.session_id, "project_id=" .. record.project_id, "job_id=" .. id, ""}, "\n")
            if settlement and settlement:sub(1, #binding) == binding
                and settlement:sub(#binding + 1, #binding + 10) == "uncertain\n" then
                record.state = "unreachable"
                record.error = "Render publication could not confirm rollback. Owned staging was retained."
                return record
            end
        end
        local manifest
        if verified then
            manifest = store.read_private_record(manifest_path(owner))
        else
            manifest = store.manifest(owner)
        end
        local process_gone = manifest and manifest.instance_id == owner and manifest.session_id == record.session_id
            and store.process_alive(manifest) == false
        if verified and fast_client() and owner == instance_id and active[record.state]
            and record.session_id ~= session_id and manifest and manifest.instance_id == instance_id
            and manifest.session_id == session_id and not record.artifact_producer
            and not record.render_transaction then
            -- A replacement bridge cannot resume an older Lua coroutine.
            -- An external producer may still be alive and needs its own proof.
            persist_terminal_inference(record, "lost",
                "The originating bridge session ended before this Lua job completed.")
        elseif process_gone and not record.render_transaction then
            -- Concrete owner-process death is terminal evidence.
            persist_terminal_inference(record, "lost",
                "The owning REAPER process ended before this job recorded a terminal outcome.")
        elseif process_gone or type(record.deadline_unix_ms) == "number" and now >= record.deadline_unix_ms then
            -- Elapsed time alone cannot expire or clean a job whose owner may
            -- still be alive or blocked in native code.
            record.state = "unreachable"
            record.error = "The Lua job deadline elapsed without an owner-side terminal transition. "
                .. "Native work may still be running."
        elseif not manifest or type(manifest.heartbeat_unix_ms) ~= "number"
            or manifest.heartbeat_unix_ms == 0 or now - manifest.heartbeat_unix_ms >= 10000 then
            record.state = "unreachable"
            record.error = "The originating bridge stopped responding. Native work may still be running."
        end
    end
    return record
end

function store.write_job(record)
    local owner = record.instance_id
    check(is_id(owner) and job_owner(record.job_id) == owner, "Invalid Lua job journal owner.")
    if capture_pending and capture_pending.id == record.job_id
        and store.poll_capture_progress(capture_pending.ticket) == nil then
        return false, "capture_pending"
    end
    -- A dead host can leave its mirror inside rename. Once through the lock
    -- the orphan cannot publish again (closed() checks parent identity).
    if record.persistence_phase == "terminal_inferred" and process_identity_kind == "linux-proc-start"
        and not progress_barrier(owner) then return false end
    local path = job_path(owner, record.job_id)
    if not windows and owner == instance_id and record.session_id == session_id
        and record.state == "running" and record.progress ~= nil then
        local ok = publish_reserved(progress_files, jobs_directory, path, record)
        if ok ~= nil then return ok end
    end
    return publish(path, record, nil, true)
end

function store.remove_job(id)
    local owner = job_owner(id)
    check(owner, "Invalid Lua job ID.")
    if owner ~= instance_id then return false end
    local record = store.read_job(id, true)
    if not record or not terminal[record.state]
        or store.job_artifact_pending(record) then return false end
    local removed = os.remove(job_path(owner, id))
    if removed then
        -- Remove only the exact matching core projection sidecar with this
        -- terminal journal. A foreign or malformed sidecar is left pinned.
        local sidecar = store.read_private_record(job_sidecar_path(record), 64 * 1024)
        if sidecar and valid_job_sidecar(sidecar, record) then
            os.remove(job_sidecar_path(record))
        end
    end
    return removed
end

enumerate = function(directory_name, enumerate_name, visitor)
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
    local client = fast_client()
    local function consider(owner, filename)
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
    end
    local function collect(owner)
        if not is_id(owner) then return end
        local path = path_join(path_join(instances, owner), "jobs")
        if client then
            local state, entries = fast_inventory(path, 512)
            if state ~= "readable" then return end
            for filename in pairs(entries) do consider(owner, filename) end
        else
            enumerate(path, reaper.EnumerateFiles, function(filename)
                consider(owner, filename)
            end)
        end
    end
    if local_only then
        collect(instance_id)
    elseif client then
        for _, owner in ipairs(store.instances(512)) do collect(owner) end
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
store.create_private_file = private_create
store.read_record, store.publish_record = read_current, publish
function store.publish_private_record(path, value, limit, owner)
    return publish(path, value, limit, true, owner)
end
store.read_bytes, store.publish_bytes = read_bytes, publish_bytes
store.open_private_stream = store.open_private_stream
store.write_worker_pcm = store.write_worker_pcm
store.enumerate = enumerate
if store._trace_event then store._trace_event("store_loaded") end
return store
