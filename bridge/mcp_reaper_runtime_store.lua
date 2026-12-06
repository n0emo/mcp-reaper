local json, check, root, instance_id, session_id, existing = ...
local store = {}
local separator = package.config:sub(1, 1)
local windows = separator == "\\"
local max_record_bytes = 2 * 1024 * 1024

local function path_join(parent, name)
    if parent:sub(-1) == separator then return parent .. name end
    return parent .. separator .. name
end

local function quote(path)
    return "'" .. path:gsub("'", "'\\''") .. "'"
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
    if windows then return true end
    local ok = os.execute("umask 077; : 2>/dev/null > " .. quote(path))
    return ok == true or ok == 0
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
store.instance_id = instance_id
store.session_id = session_id
store.artifacts_directory = path_join(directory, "artifacts-v1")
store.artifact_workers_directory = path_join(directory, "artifact-workers-v1")
store.retired_generations_directory = path_join(directory, "retired-generations-v1")
store.bridge_version = "0.1.5"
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

local function base64(value)
    local digits = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    local encoded = {}
    for i = 1, #value, 3 do
        local a, b, c = value:byte(i, i + 2)
        local n = (a << 16) | ((b or 0) << 8) | (c or 0)
        local function digit(shift)
            local j = ((n >> shift) & 63) + 1
            return digits:sub(j, j)
        end
        encoded[#encoded + 1] = digit(18) .. digit(12) .. (b and digit(6) or "=") .. (c and digit(0) or "=")
    end
    return table.concat(encoded)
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
        local function ps(value) return "'" .. value:gsub("'", "''") .. "'" end
        local script = "$root=" .. ps(root) .. "\n$relative=" .. ps(relative)
            .. "\n$operation=" .. ps(operation) .. "\n$expected=" .. ps(expected or "")
            .. "\n$limit=" .. tostring(limit) .. "\n" .. powershell_metadata
        return io.popen('powershell.exe -NoProfile -NonInteractive -Command "'
            .. "& ([scriptblock]::Create([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('"
            .. base64(script) .. "'))))" .. '" 2>NUL', "r")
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
        or name == "reservation.json" or name == "payload" or name == "payload.part" then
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

local function manifest_path(owner)
    return path_join(instances, owner .. ".json")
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

local function publish_bytes(path, source, limit, private)
    if #source > (limit or max_record_bytes) then return false end
    local temporary = path .. "." .. session_id .. ".tmp"
    if private then
        os.remove(temporary)
        if not private_create(temporary) then return false end
    end
    local file = io.open(temporary, "wb")
    if not file then
        os.remove(temporary)
        return false
    end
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

local function publish(path, value, limit, private)
    return publish_bytes(path, json.encode(value), limit, private)
end

read_current = function(path, limit)
    return read(path, limit) or (windows and read(path .. ".previous", limit) or nil)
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
    return publish_bytes(control_path(directory_name, name), encoded, max_control_bytes, true)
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

function store.worker_exit_confirmed(id, owner)
    if not valid_worker_owner(id, owner) then return false, "Missing exact private worker owner." end
    local path = worker_directory(id)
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

local process_identity_kind, pid, process_start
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
store.process_start_kind = process_identity_kind
store.process_identity_kind = process_identity_kind
store.process_id = pid
store.process_start = process_start

function store.process_identity(process_id, kind)
    process_id = numeric_pid(process_id)
    if not process_id or (kind ~= "linux-proc-start" and kind ~= "posix-ps-start") then
        return {kind = kind, process_id = process_id, state = "error"}
    end
    local measured, started, state
    if kind == "linux-proc-start" then
        measured, started, state = read_linux_process(process_id)
    else
        measured, started, state = read_posix_process(process_id)
    end
    return {kind = kind, process_id = process_id, process_start = started, state = state}
end

function store.process_alive(manifest)
    if not manifest or type(manifest.process_id) ~= "string"
        or not manifest.process_id:match("^%d+$")
        or type(manifest.process_start) ~= "string" then return end
    local kind = manifest.process_start_kind or manifest.process_identity_kind
    if kind ~= "linux-proc-start" and kind ~= "posix-ps-start" then return end
    local measured = store.process_identity(manifest.process_id, kind)
    if measured.state == "absent" then return false end
    if measured.state ~= "alive" or not measured.process_start then return end
    return measured.process_start == manifest.process_start
end

function store.manifest(owner)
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
    local proof = read_current(store.retired_generation_path(generation.session_id), 64 * 1024)
    if not proof or proof.version ~= 1 or proof.instance_id ~= instance_id
        or proof.session_id ~= generation.session_id or proof.writes_stopped ~= true
        or (proof.reason ~= "bridge_replaced" and proof.reason ~= "shutdown")
        or type(proof.process_id) ~= "string" or type(proof.process_start) ~= "string"
        or (proof.process_start_kind ~= "linux-proc-start" and proof.process_start_kind ~= "posix-ps-start") then
        return false
    end
    if generation.process_id ~= nil and tostring(generation.process_id) ~= proof.process_id then return false end
    if generation.process_start ~= nil and generation.process_start ~= proof.process_start then return false end
    if generation.process_start_kind ~= nil and generation.process_start_kind ~= proof.process_start_kind then
        return false
    end
    return true
end

function store.heartbeat(stopping)
    if stopping then
        local current = read_current(manifest_path(instance_id))
        if not current or current.session_id ~= session_id then return true end
    end
    return publish(manifest_path(instance_id), {
        instance_id = instance_id, session_id = session_id, spool_directory = directory,
        heartbeat_unix_ms = stopping and 0 or os.time() * 1000, reaper_version = reaper.GetAppVersion(),
        bridge_version = store.bridge_version, artifact_worker_protocol = store.artifact_worker_protocol,
        process_id = pid, process_start = process_start, process_start_kind = process_identity_kind,
    }, nil, true)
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
        local manifest
        if verified then
            manifest = store.read_private_record(manifest_path(owner))
        else
            manifest = store.manifest(owner)
        end
        local process_gone = manifest and manifest.instance_id == owner and manifest.session_id == record.session_id
            and store.process_alive(manifest) == false
        if process_gone then
            -- Concrete owner-process death is terminal evidence.
            persist_terminal_inference(record, "lost",
                "The owning REAPER process ended before this job recorded a terminal outcome.")
        elseif type(record.deadline_unix_ms) == "number" and now >= record.deadline_unix_ms then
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
function store.publish_private_record(path, value, limit)
    return publish(path, value, limit, true)
end
store.read_bytes, store.publish_bytes = read_bytes, publish_bytes
store.enumerate = enumerate
return store
