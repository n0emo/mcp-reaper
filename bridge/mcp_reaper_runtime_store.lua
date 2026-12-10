local json, check, root, instance_id, session_id, existing = ...
local store = {}
local separator = package.config:sub(1, 1)
local windows = separator == "\\"
local max_record_bytes = 2 * 1024 * 1024
local win
local windows_cleanup
local fast_client, fast_inventory, fast_read_private_bytes, fast_ensure_directory
local fast_suspend = false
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
    local mark = reaper.time_precise()
    local command = "umask 077; : 2>/dev/null > " .. quote(path)
    if _G.mcp_latency then _G.mcp_latency("prepare_command", mark) end
    mark = reaper.time_precise()
    local ok = os.execute(command)
    if _G.mcp_latency then _G.mcp_latency("private_create_execute", mark) end
    return ok == true or ok == 0
end

local function windows_directory(path, exclusive)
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
        local native = path:gsub("/", "\\")
        local status = os.execute('cmd.exe /D /C mkdir "' .. native:gsub('"', '""') .. '" >NUL 2>NUL')
        return status == true or status == 0
    end
    local status = os.execute("umask 077; /bin/mkdir -- " .. quote(path) .. " 2>/dev/null")
    return status == true or status == 0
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
store.artifact_workers_directory = path_join(directory, "artifact-workers-v1")
store.retired_generations_directory = path_join(directory, "retired-generations-v1")
store.bridge_version = "0.2.0"
store.artifact_worker_protocol = 1
-- Atomic visibility only by default. A trusted parent may install a private-file
-- sync callback; this is never reachable from MCP input.
local private_sync
store.durability = "atomic_unsynced"
store.durability_mode = store.durability
function store.set_private_sync(callback)
    check(callback == nil or type(callback) == "function", "Private sync must be a trusted function or nil.")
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

local function metadata_pipe(path, operation, limit, expected)
    local prefix = root:sub(-1) == separator and root or root .. separator
    if path:sub(1, #prefix) ~= prefix then return nil end
    local relative = path:sub(#prefix + 1):gsub("\\", "/")
    if relative == "" or relative:find("//", 1, true) or relative:sub(1, 1) == "/"
        or relative:sub(-1) == "/" then return nil end
    for part in relative:gmatch("[^/]+") do
        if part == "." or part == ".." or part:find("[:%z]") then return nil end
    end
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
    local pipe = metadata_pipe(path, "inventory", limit)
    if not pipe then return "unreadable" end
    local state, entries, count = pipe:read("*l"), {}, 0
    if state == "readable" then
        for line in pipe:lines() do
            local name, kind, size, identity = line:match("^([0-9a-f]+) (%a+) (%d+) ([0-9:.]+)$")
            name, size = name and unhex(name), size and math.tointeger(tonumber(size))
            count = count + 1
            if not name or not size or entries[name] or count > limit then state = "unreadable"; break end
            entries[name] = {kind = kind, size = size, identity = identity}
        end
    end
    if not pipe_ok(pipe) or (state ~= "readable" and state ~= "absent") then return "unreadable" end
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
        elseif rest == "" and first:match("^mcp%-render%-[0-9a-f]+%.transaction$") then
            return {direct = true, exclusive = mode == "create_new"}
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
    local write_at = reaper.time_precise()
    local written = file:write(source)
    if _G.mcp_latency then _G.mcp_latency("write_temporary", write_at) end
    local close_at = reaper.time_precise()
    local closed = file:close()
    if _G.mcp_latency then _G.mcp_latency("close_temporary", close_at) end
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
    owner = fast_owner_for(ref_, value, owner)
    if not owner then return false end
    mode = mode or "replace"
    if #source > 256 * 1024 then
        return fast_stream_write(client, ref_, owner, source, mode)
    end
    local hex = source:gsub("(.)", function(pair) return ("%02x"):format(pair:byte()) end)
    local response, failure = fast_await(client, "write_batch", {
        owner = owner,
        entries = json.array({{ref = ref_, mode = mode, data_hex = hex}}),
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
    if row.status == "absent" then return "absent" end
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
        local ok = os.execute('cmd.exe /D /C mkdir "' .. filename:gsub('"', '""') .. '" >NUL 2>NUL')
        if ref_.exclusive then return ok == true or ok == 0 end
        return true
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

local function publish_bytes(path, source, limit, private, owner, mode)
    if #source > (limit or max_record_bytes) then return false end
    if fast_client and fast_client() and not fast_suspend then
        return fast_write_bytes(path, source, limit, mode or "replace", owner)
    end
    local traced_at = reaper.time_precise()
    local temporary = path .. "." .. session_id .. ".tmp"
    if windows and private and not private_sync then
        os.remove(temporary)
        return win.private_publish(temporary, path, source)
    end
    if private then
        local mark = reaper.time_precise()
        os.remove(temporary)
        if _G.mcp_latency then _G.mcp_latency("remove_temporary", mark) end
        mark = reaper.time_precise()
        if not private_create(temporary) then return false end
        if _G.mcp_latency then _G.mcp_latency("private_create", mark) end
    end
    local open_at = reaper.time_precise()
    local file = io.open(temporary, windows and private and "r+b" or "wb")
    if _G.mcp_latency then _G.mcp_latency("open_temporary", open_at) end
    if not file then
        os.remove(temporary)
        return false
    end
    local write_at = reaper.time_precise()
    local written = file:write(source)
    if _G.mcp_latency then _G.mcp_latency("write_temporary", write_at) end
    local close_at = reaper.time_precise()
    local closed = file:close()
    if _G.mcp_latency then _G.mcp_latency("close_temporary", close_at) end
    if written and closed then
        if private and private_sync then
            local synced, problem = pcall(private_sync, temporary)
            if not synced or problem ~= true then
                os.remove(temporary)
                return false
            end
        end
        local replace_at = reaper.time_precise()
        local replaced = store.replace_file(temporary, path)
        if _G.mcp_latency then _G.mcp_latency("replace_file", replace_at) end
        if _G.mcp_latency then _G.mcp_latency("publish_bytes", traced_at) end
        if replaced then return true end
    end
    os.remove(temporary)
    return false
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
    local encoded_at = reaper.time_precise()
    local encoded = json.encode(value)
    if _G.mcp_latency then _G.mcp_latency("encode_record", encoded_at) end
    return publish_bytes(path, encoded, limit, private, owner, mode)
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
        if index == 22 then return owner, field, "alive" end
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

-- Windows process creation FILETIME (100 ns ticks since 1601) is stable across
-- PID reuse. Get-Process uses the same creation time as GetProcessTimes; a
-- missing process is ObjectNotFound, while access or query failures stay
-- unknown instead of becoming false death evidence.
local function read_windows_process(pid)
    pid = numeric_pid(pid)
    if not pid then return nil, nil, "error" end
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

-- io.popen on Windows starts cmd.exe, so the PowerShell helper's parent is the
-- REAPER process one level up. The creation timestamp is read from that exact
-- parent after skipping a cmd.exe shell wrapper.
local function read_windows_current()
    local script = "$ErrorActionPreference = 'Stop'\n"
        .. "try {\n"
        .. "  $self = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $PID) -ErrorAction Stop\n"
        .. "  if ($null -eq $self) { [Console]::Write('error'); return }\n"
        .. "  $parentId = [uint32]$self.ParentProcessId\n"
        .. "  $depth = 0\n"
        .. "  while ($depth -lt 4) {\n"
        .. "    $parent = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $parentId) -ErrorAction Stop\n"
        .. "    if ($null -eq $parent) { [Console]::Write('error'); return }\n"
        .. "    if ($parent.Name -ne 'cmd.exe' -and $parent.Name -ne 'cmd') { break }\n"
        .. "    $parentId = [uint32]$parent.ParentProcessId\n"
        .. "    $depth = $depth + 1\n"
        .. "  }\n"
        .. "  $process = Get-Process -Id $parentId -ErrorAction Stop\n"
        .. "  [Console]::WriteLine($parentId.ToString())\n"
        .. "  [Console]::Write($process.StartTime.ToUniversalTime().ToFileTimeUtc().ToString())\n"
        .. "} catch { [Console]::Write('error') }"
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

local function manifest_value(stopping)
    return {
        instance_id = instance_id, session_id = session_id, spool_directory = directory,
        heartbeat_unix_ms = stopping and 0 or os.time() * 1000, reaper_version = reaper.GetAppVersion(),
        bridge_version = store.bridge_version, artifact_worker_protocol = store.artifact_worker_protocol,
        process_id = pid, process_start = process_start, process_start_kind = process_identity_kind,
    }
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
        local current = read_current(manifest_path(instance_id))
        if not current or current.session_id ~= session_id then return true end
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
        if process_gone and not record.render_transaction then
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
    return publish(job_path(owner, record.job_id), record, nil, true)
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
return store
