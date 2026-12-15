-- Bounded audio capture and the private analysis worker protocol.
--
-- All DSP, buffering, digests and the immutable store live outside REAPER. This
-- module performs one bounded native accessor read per deferred turn, writes at
-- most two unacknowledged interleaved float64 blocks, and hands control files to
-- the companion `mcp-reaper artifact-worker` process.
--
-- The distribution-owned manifest is `artifact-worker.json` beside the
-- installed Lua modules (installer layout) or beside the bridge directory
-- (documented archive layout) and uses the package-bridge format:
--   {schema_version=1, kind="mcp-reaper-artifact-worker", worker_protocol=1,
--    bridge_version=<bridge version>, target=<rust target triple>,
--    path=<relative executable path>, bytes=<size>, sha256=<64 hex>,
--    build={version=<bridge version>, source_commit=<40 hex>, target=...},
--    owner={kind="package-archive"|"mcp-reaper-install", ...}}
-- The executable path is resolved relative to the manifest directory and must
-- stay inside it. Its owner, regular-file status, size, digest and target are
-- verified before any launch. Manifest or binary mismatches fall back to the
-- bounded legacy analysis path. POSIX launches through the fixed Perl verifier;
-- Windows verifies the same fields in a generated PowerShell supervisor and
-- launches a private worker.exec snapshot after the worker self-locks.
local json, check, common, context = ...
local analysis = {}
local store, runtime = context.store, context.runtime
local separator = package.config:sub(1, 1)
local windows = separator == "\\"
local max_capture_bytes = 268435456
local max_frames = 33554432
local max_bins = 65536
local max_scalar_block = 4096
local max_frame_block = 1024
local max_queue_blocks = 2
local max_worker_slots = 2
local control_limit = 16 * 1024
local worker_start_timeout = 10
local worker_heartbeat_timeout = 10
-- The launcher publishes the helper result, waits for cancellation, then
-- applies TERM at +2s and KILL at +4s before writing worker.exit.  Confirmed
-- cancellation must outlive that sequence and its publication.
local worker_cancel_grace = 8
-- Normal completion has no TERM/KILL sequence, but keep a separate deadline so
-- publication latency is never reported as a false loss.
local worker_completion_grace = 8
local worker_manifest_name = "artifact-worker.json"
local worker_protocol = 1
local analysis_deadline_seconds = 600
local max_legacy_deadline_seconds = 3600
-- Separate from the caller deadline: bounds slot waiting and worker execution
-- when the caller omitted deadline_seconds entirely.
local worker_safety_deadline_seconds = 3600
local capture_turn_budget_seconds = 0.05
local analysis_reserve_seconds = 120
local max_analysis_capture_seconds = analysis_deadline_seconds - analysis_reserve_seconds
local active_workers = 0
local active_worker_records = {}
local worker_error_codes = {
    invalid_request = true, unavailable = true, range = true, limit = true, quota = true,
    path_denied = true, source_changed = true, worker_unavailable = true, worker_lost = true,
    deadline = true, cancelled = true, io = true, corrupt = true, unsupported_format = true,
}

-- Exact private worker-directory names for secure maintenance. Unknown files
-- remain pinned; only these names and the bounded block/control-temp patterns
-- may be reclaimed after confirmed death and the worker lock is free.
analysis.worker_maintenance_files = {
    "request.json", "ready.json", "sealed.json", "progress.json", "cancel.json",
    "finished.json", "error.json", "input.part", "waveform.part",
    "worker.sh", "worker.ps1", "worker.pid", "worker.pid.part",
    "worker.exit", "worker.exit.part", "worker.log", "worker.log.err", "worker.exec", "worker-cleanup.json",
    ".worker.lock", ".ready.json.tmp", ".progress.json.tmp", ".error.json.tmp",
    ".finished.json.tmp", ".waveform.part.tmp",
}
analysis.worker_maintenance_patterns = {
    block_pcm = "^block%-%d+%.pcm$",
    block_part = "^block%-%d+%.part$",
    control_temp = "^[a-z0-9%-]+%.json%.[0-9a-f]+%.tmp$",
    control_previous = "^[a-z0-9%-]+%.json%.previous$",
}

local function quote(value)
    return "'" .. value:gsub("'", "'\\''") .. "'"
end

local function integer(value, minimum, maximum)
    return common.integer(value, minimum, maximum)
end

local function raise(code, message)
    error("ARTIFACT[" .. code .. "]:" .. message, 0)
end

local function run_command(command)
    local pipe = io.popen(command, "r")
    if not pipe then return nil end
    local value = pipe:read("*a")
    local ok = pipe:close()
    if not ok then return nil end
    return value
end

local function trimmed(value)
    return value and value:match("^%s*(.-)%s*$") or nil
end

local function host_os()
    return trimmed(run_command("uname -s 2>/dev/null"))
end

local function strip_separator(path)
    return (path:gsub("[/\\]+$", ""))
end

local function current_resource_directory()
    if type(reaper.GetResourcePath) ~= "function" then return nil end
    local ok, path = pcall(reaper.GetResourcePath)
    if not ok or type(path) ~= "string" or #path == 0 or #path > 4096
        or path:find("[%z\r\n]") then
        return nil
    end
    if path:sub(-1) ~= "/" and path:sub(-1) ~= "\\" then path = path .. separator end
    return path
end

-- This program runs in a system interpreter, never in the candidate worker.
-- It holds the installer's shared resource lock from inventory through exec.
-- All pathname reads and hashing are done here, outside the REAPER event loop.
-- Reserve both launch names exclusively. Keep the creator's device/inode
-- proofs and pin both files in Lua until the single cleanup pass. Never
-- derive cleanup authority from the contents of a receipt or a job file.
local launch_files_program = [==[
use strict;
use warnings;
use Fcntl qw(:DEFAULT :mode O_NOFOLLOW O_NONBLOCK);
use Errno qw(ENOENT);
umask 077;
my ($op, $base, $arg, $proof, $committed) = @ARGV;
sub identity {
    my (@s) = @_;
    return '' unless @s && S_ISREG($s[2]) && $s[4] == $> && !($s[2] & 0077);
    return "$s[0]:$s[1]";
}
sub retire {
    my ($path, $id, $links) = @_;
    return unless defined $id && length $id;
    my @s = lstat($path);
    return unless identity(@s) eq $id && $s[3] == $links;
    unlink($path);
}
my ($runner, $part, $receipt) = map { "$base.$_" } qw(sh part json);
if ($op eq 'release') {
    retire($runner, $arg, 1);
    if ($committed) {
        my @stage = lstat($part);
        retire($receipt, $proof, identity(@stage) eq $proof ? 2 : 1);
    }
    retire($part, $proof, 1);
    exit 0;
}
die unless $op eq 'reserve';
my ($script, $stage, $script_id, $stage_id);
my $ok = eval {
    !lstat($receipt) && $! == ENOENT or die;
    my $flags = O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_NONBLOCK;
    sysopen($stage, $part, $flags, 0600) or die;
    $stage_id = identity(stat($stage)) or die;
    sysopen($script, $runner, $flags, 0600) or die;
    $script_id = identity(stat($script)) or die;
    my $data = "$arg $stage_id\n";
    syswrite($script, $data) == length($data) or die;
    syswrite($stage, $proof) == length($proof) or die;
    identity(lstat($runner)) eq $script_id && identity(lstat($part)) eq $stage_id or die;
    1;
};
if (!$ok) {
    retire($runner, $script_id, 1);
    retire($part, $stage_id, 1);
    exit 1;
}
print "$script_id $stage_id\n";
]==]

local function reserve_launch(mcp, base, script, tag)
    local helper = "/usr/bin/env -i PATH=/usr/bin:/bin /usr/bin/perl -e " .. quote(launch_files_program) .. " -- "
    local result = run_command(helper .. "reserve " .. quote(base) .. " " .. quote(script) .. " " .. quote(tag))
    local runner_id, stage_id = (result or ""):match("^(%d+:%d+) (%d+:%d+)\n$")
    check(runner_id and stage_id, "Cannot reserve private PCM launch files.")
    local runner, stage
    mcp.finally(function()
        -- Only a committed link has a receipt name to retire. Never infer
        -- ownership merely from a link appearing next to the reservation.
        local committed = stage and stage:seek("end", -1) and stage:read(1) == "\n"
        pcall(run_command, helper .. "release " .. quote(base) .. " " .. runner_id .. " " .. stage_id
            .. (committed and " 1" or " 0"))
        if runner then runner:close() end
        if stage then stage:close() end
    end)
    runner = io.open(base .. ".sh", "rb")
    stage = io.open(base .. ".part", "rb")
    local expected = script .. " " .. stage_id .. "\n"
    check(runner and runner:read(#expected + 1) == expected
        and stage and stage:setvbuf("no") and stage:read(#tag + 1) == tag,
        "The private PCM launch reservation changed.")
    return stage
end

local supervisor_program = [==[
use strict;
use warnings;
use Cwd qw(getcwd);
use Errno qw(ENOENT EINTR);
use Fcntl qw(:DEFAULT :flock :mode F_SETFD O_DIRECTORY O_NOFOLLOW O_NONBLOCK);
use POSIX qw(uname WNOHANG _exit);
use Time::HiRes qw(lstat stat sleep clock_gettime CLOCK_MONOTONIC);
use JSON::PP ();
use Digest::SHA qw(sha256_hex);

my ($operation, $source_path, $resource_path, $version, $protocol, $bridge, $job, $owner_json, $tag, $stage_id) = @ARGV;
my $json = JSON::PP->new->utf8->canonical->max_depth(32);
my $control_limit = 16 * 1024;
my $binary_limit = 128 * 1024 * 1024;
my $manifest_name = 'artifact-worker.json';
my $installed = 'Scripts/mcp-reaper';
my $receipt_path = '.mcp-reaper/install-receipt.json';
my $worker_receipt_path = '.mcp-reaper/artifact-worker-receipt.json';
my (@inputs, @roots, $install_lock);
umask 077;

sub refuse { die "$_[0]\n"; }
sub object {
    my ($data, $what) = @_;
    my $value = eval { $json->decode($data) };
    ref($value) eq 'HASH' or refuse("$what is not a valid JSON object.");
    return $value;
}
sub equal { $json->encode($_[0]) eq $json->encode($_[1]) }
sub hex_digest { defined $_[0] && $_[0] =~ /\A[0-9a-f]{64}\z/ }
sub absolute_path {
    my ($path) = @_;
    defined $path && length($path) <= 4096 && $path !~ /[\x00\r\n\\]/
        or refuse('The worker path is invalid.');
    $path = getcwd() . "/$path" unless $path =~ m{\A/};
    $path =~ s{/+\z}{};
    return $path;
}
sub enter { chdir($_[0]) or refuse('Could not enter an owned directory.'); }
sub owned_directory {
    my ($path, $private) = @_;
    sysopen(my $dir, $path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_NONBLOCK)
        or refuse("Could not open the owned directory $path.");
    my @meta = stat($dir);
    @meta && S_ISDIR($meta[2]) && $meta[4] == $>
        && !($meta[2] & ($private ? 0077 : 0022))
        or refuse("The directory $path is not privately controlled by this user.");
    return $dir;
}
sub owned_file {
    my ($base, $relative, $optional, $limit, $what) = @_;
    my @parts = split '/', $relative, -1;
    @parts && @parts <= 64 && length($relative) <= 4096 or refuse("$what has an unsafe relative path.");
    for (@parts) {
        /\A[A-Za-z0-9_.-]+\z/ && $_ ne '.' && $_ ne '..'
            or refuse("$what has an unsafe relative path.");
    }
    enter($base);
    for my $component (@parts[0 .. $#parts - 1]) {
        return if $optional && !lstat($component) && $! == ENOENT;
        enter(owned_directory($component, 0));
    }
    my $name = $parts[-1];
    my @named = lstat($name);
    return if !@named && $optional && $! == ENOENT;
    @named && S_ISREG($named[2]) && $named[4] == $> && !($named[2] & 0022)
        && $named[7] <= $limit
        or refuse("$what is not a bounded, owned regular file.");
    sysopen(my $file, $name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        or refuse("$what cannot be opened as an owned regular file.");
    my @meta = stat($file);
    @meta && signature(\@meta) eq signature(\@named)
        or refuse("$what changed while it was being opened.");
    return ($file, \@meta);
}
sub signature { join ':', @{$_[0]}[0, 1, 2, 3, 4, 7], map { sprintf '%.9f', $_ } @{$_[0]}[9, 10] }
sub bytes {
    my ($file, $limit, $what) = @_;
    my $data = '';
    while (length($data) <= $limit) {
        my $left = $limit + 1 - length($data);
        my $count = sysread($file, $data, $left < 1048576 ? $left : 1048576, length($data));
        defined $count or refuse("Could not read $what.");
        last unless $count;
    }
    length($data) <= $limit or refuse("$what exceeds its verification size limit.");
    return $data;
}
sub input {
    my ($base, $path, $optional, $limit, $what) = @_;
    my ($file, $before) = owned_file(@_);
    return unless $file;
    my $data = bytes($file, $limit, $what);
    my @after = stat($file);
    @after && length($data) == $before->[7] && signature($before) eq signature(\@after)
        or refuse("$what changed during verification.");
    push @inputs, [$base, $path, $limit, $what, signature($before)];
    return ($data, $before);
}
sub canonical_directory {
    enter($_[0]);
    my $path = getcwd();
    defined $path or refuse('The canonical worker directory is unavailable.');
    return $path;
}
sub remember_root {
    my ($directory) = @_;
    my $path = canonical_directory($directory);
    my @meta = stat($directory);
    push @roots, [$path, @meta[0, 1]];
    return $path;
}
sub recheck_generation {
    for my $entry (@roots) {
        my ($path, $device, $inode) = @$entry;
        my @current = stat(owned_directory($path, 0));
        @current && $current[0] == $device && $current[1] == $inode
            or refuse('The verified installation directory was replaced.');
    }
    for my $entry (@inputs) {
        my ($base, $path, $limit, $what, $expected) = @$entry;
        my (undef, $meta) = owned_file($base, $path, 0, $limit, $what);
        signature($meta) eq $expected or refuse("$what changed before worker launch.");
    }
}
sub marker {
    my ($data, $prefix, $required) = @_;
    my $first = index($data, $prefix);
    return if $first < 0 && !$required;
    my $start = $first + length($prefix);
    my $end = index($data, "\n", $start);
    $first >= 0 && index($data, $prefix, $first + 1) < 0
        && $end >= $start && $end - $start <= $control_limit
        or refuse('The binary has a missing, duplicate or invalid build identity marker.');
    return substr($data, $start, $end - $start);
}
sub host_architecture {
    my ($system, undef, undef, undef, $machine) = uname();
    my $arm = $machine eq 'arm64' || $machine eq 'aarch64';
    my $x64 = $machine eq 'x86_64' || $machine eq 'amd64';
    $arm || $x64 or refuse('The analysis worker does not support this host architecture.');
    my $cpu = $arm ? 'aarch64' : 'x86_64';
    return ("$cpu-apple-darwin", $arm ? 0x0100000c : 0x01000007) if $system eq 'Darwin';
    return ("$cpu-unknown-linux-gnu", $arm ? 0xb7 : 0x3e) if $system eq 'Linux';
    refuse('The analysis worker does not support this OS.');
}
sub bridge_manifest_marker {
    my ($binary) = @_;
    my $prefix = "MCP_REAPER_BRIDGE_MANIFEST_V1\n";
    my $position = 0;
    my $digest;
    while (($position = index($binary, $prefix, $position)) >= 0) {
        my $start = $position + length($prefix);
        my $end = index($binary, "\n", $start);
        last if $end < 0;
        my $candidate = substr($binary, $start, $end - $start);
        if (hex_digest($candidate)) {
            refuse('The binary has a duplicate complete bridge manifest digest.')
                if defined $digest;
            $digest = $candidate;
        }
        $position = $end + 1;
    }
    return $digest;
}

sub verify_build {
    my ($binary, $record, $target, $cpu) = @_;
    my $darwin = $target =~ /darwin\z/;
    my $architecture = $darwin
        ? substr($binary, 0, 4) eq "\xcf\xfa\xed\xfe" && unpack('V', substr($binary, 4, 4)) == $cpu
        : substr($binary, 0, 4) eq "\x7fELF" && unpack('v', substr($binary, 18, 2)) == $cpu;
    $architecture or refuse('The artifact worker binary architecture does not match its target.');
    my $build = object(marker($binary, "MCP_REAPER_BUILD_IDENTITY_V1\n", 1), 'The embedded build identity');
    my $source = $build->{source};
    ($build->{schema_version} // 0) == 1 && ($build->{version} // '') eq $version
        && ($build->{target} // '') eq $target && ref($source) eq 'HASH'
        && ($source->{kind} // '') eq 'git-worktree-sha256-v2' && hex_digest($source->{sha256})
        && exists $source->{base_commit} && (!defined $source->{base_commit}
            || $source->{base_commit} =~ /\A[0-9a-f]{40}\z/)
        && JSON::PP::is_bool($source->{dirty})
        && equal($record->{build}, {version => $version, target => $target,
            source_commit => $source->{base_commit}, source => $source})
        or refuse('The artifact worker manifest source identity does not match the binary.');
    my $modules = bridge_manifest_marker($binary);
    return $modules;
}
sub module_manifest_digest {
    my ($rows) = @_;
    return sha256_hex($json->encode({schema_version => 1, name => 'mcp-reaper',
        version => $version, files => [sort { $a->{destination} cmp $b->{destination} } @$rows]}));
}
sub installed_binding {
    my ($root, $identity, $manifest, $manifest_hash, $digest, $embedded_modules, $target) = @_;
    my ($main_data) = input($root, $receipt_path, 0, $control_limit, 'The main installation receipt');
    my $main = object($main_data, 'The main installation receipt');
    my $owner = $manifest->{owner};
    my $envelope = {
        schema_version => 1, install_id => $owner->{install_id}, resource_identity => $identity,
        package_version => $version, manifest_sha256 => $main->{manifest_sha256},
        startup => $main->{startup}, owned_files => $main->{owned_files},
        source => {schema_version => 1, kind => 'artifact-worker', bridge_version => $version,
            worker_protocol => 0 + $protocol, target => $target, manifest_sha256 => $manifest_hash,
            executable_sha256 => $digest, build => $manifest->{build}},
    };
    equal($main, $envelope) && hex_digest($main->{manifest_sha256})
        && ref($main->{startup}) eq 'HASH' && ref($main->{owned_files}) eq 'ARRAY'
        && @{$main->{owned_files}} >= 1 && @{$main->{owned_files}} <= 1024
        && keys(%$owner) == 3 && ($owner->{resource_identity} // '') eq $identity
        && ($owner->{install_id} // '') =~ /\A[A-Za-z0-9][A-Za-z0-9_.:\/-]{0,159}\z/
        or refuse('The main installation receipt does not match the worker binding.');

    my ($receipt_data) = input($root, $worker_receipt_path, 0, $control_limit, 'The worker receipt');
    my $receipt = object($receipt_data, 'The worker receipt');
    equal($receipt, {schema_version => 1, kind => 'mcp-reaper-artifact-worker-receipt',
        install_id => $owner->{install_id}, resource_identity => $identity,
        bridge_version => $version, worker_protocol => 0 + $protocol, target => $target,
        manifest_path => "$installed/$manifest_name", manifest_sha256 => $manifest_hash,
        executable_path => "$installed/bin/mcp-reaper", executable_sha256 => $digest,
        build => $manifest->{build}, owner => $owner})
        or refuse('The worker receipt does not match the installation and executable.');

    my (@rows, %seen);
    for my $row (@{$main->{owned_files}}) {
        ref($row) eq 'HASH' && keys(%$row) == 3 && ($row->{path} // '') =~
            m{\AScripts/mcp-reaper/[A-Za-z0-9_-][A-Za-z0-9._-]*\.lua\z}
            && ($row->{kind} // '') =~ /\A(?:bridge_entry|bridge_module|documentation)\z/
            && hex_digest($row->{sha256}) && !$seen{$row->{path}}++
            or refuse('The main installation receipt has an invalid owned file.');
        my ($file) = input($root, $row->{path}, 0, 4 * 1024 * 1024, 'A main installation receipt owned file');
        sha256_hex($file) eq $row->{sha256}
            or refuse('A main installation receipt owned-file digest does not match.');
        push @rows, {destination => $row->{path}, kind => $row->{kind}, sha256 => $row->{sha256}};
    }
    my $modules = module_manifest_digest(\@rows);
    $modules eq $main->{manifest_sha256}
        && (!exists $manifest->{bridge_manifest_sha256} || $manifest->{bridge_manifest_sha256} eq $modules)
        && (defined $embedded_modules ? $embedded_modules eq $modules
            : ($manifest->{bridge_manifest_sha256} // '') eq $modules)
        or refuse('The main installation receipt is not bound to the complete bridge manifest.');
    return sha256_hex(join "\0", $main_data, $receipt_data, $manifest_hash, $digest);
}
sub archive_binding {
    my ($source, $embedded_modules) = @_;
    defined $embedded_modules or refuse('The archive executable has no authenticated complete bridge manifest.');
    enter($source);
    opendir(my $listing, '.') or refuse('Could not enumerate the archived bridge modules.');
    my @rows;
    for my $name (grep { /\.lua\z/ } readdir($listing)) {
        my ($data) = input($source, $name, 0, 4 * 1024 * 1024, 'An archived bridge module');
        push @rows, {destination => "$installed/$name", sha256 => sha256_hex($data),
            kind => $name eq 'mcp_reaper_bridge.lua' ? 'bridge_entry' : 'bridge_module'};
    }
    module_manifest_digest(\@rows) eq $embedded_modules
        or refuse('The archived bridge modules do not match the executable build manifest.');
}
sub verify_installation {
    my ($target, $cpu) = host_architecture();
    my $source_name = absolute_path($source_path);
    my $source = owned_directory($source_name, 0);
    my $source_dir = remember_root($source);
    my ($root, $identity, $base, $manifest_relative);
    if (length($resource_path)) {
        my $resource_name = absolute_path($resource_path);
        my $candidate = eval { owned_directory($resource_name, 0) };
        if ($candidate) {
            my $resource = canonical_directory($candidate);
            if ($source_dir eq "$resource/$installed") {
                $root = $candidate;
                $identity = sha256_hex($resource);
            } elsif ($source_name eq "$resource_name/$installed") {
                refuse('The installed worker source directory was relocated.');
            }
        } elsif ($source_name eq "$resource_name/$installed") {
            refuse('The installed worker resource directory is unavailable.');
        }
    }
    if ($root) {
        # The installer holds LOCK_EX on this same resource directory inode
        # until recovery/installation has finished publishing the receipts.
        flock($root, LOCK_SH | LOCK_NB) or refuse('The installation is being changed.');
        $install_lock = $root;
        enter($root);
        if (lstat('.mcp-reaper')) {
            enter(owned_directory('.mcp-reaper', 0));
            if (lstat('transactions')) {
                enter(owned_directory('transactions', 1));
                opendir(my $transactions, '.') or refuse('Could not inspect pending installation transactions.');
                for my $name (readdir($transactions)) {
                    next if $name eq '.' || $name eq '..';
                    refuse('The resource has an unresolved installation transaction.');
                }
            } elsif ($! != ENOENT) {
                refuse('The installation transaction state could not be verified.');
            }
        } elsif ($! != ENOENT) {
            refuse('The installation metadata directory could not be verified.');
        }
        ($base, $manifest_relative) = ($root, "$installed/$manifest_name");
    } else {
        my (undef, $local_manifest) = owned_file($source, $manifest_name, 1, $control_limit, 'The worker manifest');
        !$local_manifest or refuse('An installed-worker manifest must use the installed source directory.');
        enter($source);
        $base = owned_directory('..', 0);
        $manifest_relative = $manifest_name;
    }
    my $base_path = remember_root($base);
    my ($data) = input($base, $manifest_relative, 0, $control_limit, 'The artifact worker manifest');
    my $record = object($data, 'The artifact worker manifest');
    ($record->{schema_version} // 0) == 1 && ($record->{kind} // '') eq 'mcp-reaper-artifact-worker'
        && ($record->{worker_protocol} // 0) == $protocol && ($record->{bridge_version} // '') eq $version
        && ($record->{target} // '') eq $target && hex_digest($record->{sha256})
        && ref($record->{owner}) eq 'HASH'
        or refuse('The artifact worker manifest schema, protocol, build, target or digest is invalid.');
    my $kind = $record->{owner}{kind} // '';
    if ($root) {
        $kind ne 'package-archive' or refuse('A package-archive manifest cannot occupy the installed location.');
        if ($kind eq 'mcp-reaper-install') {
            ($record->{path} // '') eq 'bin/mcp-reaper'
                or refuse('The installed worker manifest path or owner is invalid.');
        } elsif ($kind eq 'reaper-package') {
            keys(%{$record->{owner}}) == 2 && ($record->{owner}{name} // '') eq 'mcp-reaper'
                && ($record->{path} // '') eq 'bin/mcp-reaper'
                or refuse('The installed package worker manifest path or owner is invalid.');
        } else {
            refuse('The installed worker manifest path or owner is invalid.');
        }
    } else {
        $kind eq 'package-archive' or refuse('An installed-worker manifest must use the installed source directory.');
        ($record->{path} // '') =~ m{(?:\A|/)mcp-reaper(?:-worker)?(?:\.exe)?\z}
            or refuse('The archive manifest executable name is invalid.');
    }
    my $relative = ($root ? "$installed/" : '') . $record->{path};
    my ($binary, $meta) = input($base, $relative, 0, $binary_limit, 'The artifact worker executable');
    my $digest = sha256_hex($binary);
    ($meta->[2] & 0100) && $digest eq $record->{sha256} && ($record->{bytes} // -1) == length($binary)
        or refuse('The artifact worker executable mode, size or digest does not match its manifest.');
    my $modules = verify_build($binary, $record, $target, $cpu);
    my $manifest_hash = sha256_hex($data);
    my $generation;
    if ($root && $kind eq 'mcp-reaper-install') {
        $generation = installed_binding($root, $identity, $record, $manifest_hash, $digest, $modules, $target);
    } elsif ($root && $kind eq 'reaper-package') {
        defined $modules or refuse('The package executable has no authenticated complete bridge manifest.');
        (!exists $record->{bridge_manifest_sha256} || $record->{bridge_manifest_sha256} eq $modules)
            or refuse('The package manifest is not bound to the complete bridge manifest.');
        archive_binding($source, $modules);
        $generation = sha256_hex(join "\0", $manifest_hash, $digest, $modules);
    } else {
        archive_binding($source, $modules);
        $generation = sha256_hex(join "\0", $manifest_hash, $digest);
    }
    return ($binary, {available => JSON::PP::true, path => "$base_path/$relative",
        manifest => "$base_path/$manifest_relative", build => $version, target => $target,
        protocol => 0 + $protocol, generation => $generation});
}
sub publish {
    my ($name, $part, $data) = @_;
    sysopen(my $file, $part, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_NONBLOCK, 0600)
        or refuse("Could not create $part.");
    binmode($file);
    print {$file} $data or refuse("Could not write $part.");
    close($file) && rename($part, $name) or refuse("Could not publish $name.");
}
sub open_job {
    $job =~ /\A([0-9a-f]{32})-[0-9a-f]{32}\z/ or refuse('Invalid private worker job ID.');
    my $instance = $1;
    my $directory = owned_directory(absolute_path($bridge), 1);
    for my $name ('instances', $instance, 'artifact-workers-v1', $job) {
        enter($directory);
        $directory = owned_directory($name, 1);
    }
    enter($directory);
    sysopen(my $lock, '.worker.lock', O_RDWR | O_CREAT | O_NOFOLLOW | O_NONBLOCK, 0600)
        or refuse('Could not open the private worker lock.');
    my @meta = stat($lock);
    @meta && S_ISREG($meta[2]) && $meta[4] == $> && !($meta[2] & 0077) && $meta[3] == 1
        && flock($lock, LOCK_EX | LOCK_NB)
        or refuse('The worker lock is unavailable or still held.');
    my ($request) = owned_file($directory, 'request.json', 0, $control_limit, 'The worker request');
    my $record = object(bytes($request, $control_limit, 'the worker request'), 'The worker request');
    my $owner = object($owner_json, 'The launch owner');
    ($record->{protocol} // 0) == $protocol && ($record->{event} // '') eq 'capture'
        && equal($record->{owner}, $owner) && ($owner->{instance_id} // '') eq $instance
        && ($owner->{job_id} // '') eq $job
        or refuse('The worker request does not match the launch owner.');
    return ($directory, $lock, $owner);
}
sub cancelled {
    my ($directory, $owner) = @_;
    my ($cancel) = owned_file($directory, 'cancel.json', 1, $control_limit, 'The worker cancellation');
    return 0 unless $cancel;
    my $record = object(bytes($cancel, $control_limit, 'the worker cancellation'), 'The worker cancellation');
    return ($record->{protocol} // 0) == $protocol && ($record->{event} // '') eq 'cancel'
        && equal($record->{owner}, $owner);
}
sub worker_snapshot {
    my ($binary, $frozen) = @_;
    my $name = 'worker.exec';
    sysopen(my $file, $name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_NONBLOCK, 0500)
        or refuse('Could not exclusively create the private worker executable.');
    binmode($file);
    print {$file} $binary or refuse('Could not write the private worker executable.');
    close($file) or refuse('Could not finish the private worker executable.');
    sysopen(my $snapshot, $name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        or refuse('Could not open the private worker executable.');
    my @meta = stat($snapshot);
    @meta && S_ISREG($meta[2]) && $meta[4] == $> && ($meta[2] & 0777) == 0500 && $meta[3] == 1
        or refuse('The private worker executable identity is invalid.');
    my $path = "./$name";
    if ($^O eq 'linux') {
        # Run the open description, even if the installed name is replaced.
        unlink($name) or refuse('Could not detach the private worker executable.');
        fcntl($snapshot, F_SETFD, 0) or refuse('Could not retain the verified executable descriptor.');
        $path = '/proc/self/fd/' . fileno($snapshot);
    } else {
        # Darwin cannot exec a descriptor. Freeze the exclusive copy in the
        # pinned private job directory until the child has entered its image.
        system('/usr/bin/chflags', '-h', 'uchg', $name) == 0
            or refuse('Could not freeze the verified worker executable.');
        my @named = lstat($name);
        @named && $named[0] == $meta[0] && $named[1] == $meta[1]
            or refuse('The private executable changed while it was being frozen.');
        @$frozen = @meta[0, 1];
    }
    bytes($snapshot, length($binary), 'the private executable') eq $binary
        or refuse('The private worker executable does not contain the verified bytes.');
    return ($snapshot, $path);
}
sub thaw_snapshot {
    my ($frozen) = @_;
    return unless @$frozen;
    my @named = lstat('worker.exec');
    if (@named && S_ISREG($named[2]) && $named[0] == $frozen->[0] && $named[1] == $frozen->[1]
        && system('/usr/bin/chflags', '-h', 'nouchg', 'worker.exec') == 0) {
        @$frozen = ();
    }
}
sub launch_failure {
    my ($directory, $owner, $reason, $code) = @_;
    chomp $reason;
    enter($directory);
    eval { publish('error.json', '.error.json.tmp',
        $json->encode({protocol => 0 + $protocol, event => 'error', owner => $owner,
            code => ($code // 'worker_unavailable'), message => substr($reason, 0, 500)})); };
}
sub publish_handoff {
    my ($base, $value) = @_;
    my $data = $json->encode($value);
    length($data) > 32 && length($data) + 1 <= $control_limit or refuse('Invalid PCM handoff length.');
    my $part = "$base.part";
    sysopen(my $file, $part, O_RDWR | O_NOFOLLOW | O_NONBLOCK)
        or refuse('Cannot open the reserved PCM handoff.');
    my $matches = sub {
        my ($links, @s) = @_;
        return @s && S_ISREG($s[2]) && $s[4] == $> && !($s[2] & 0077)
            && $s[3] == $links && "$s[0]:$s[1]" eq $stage_id;
    };
    my $marker;
    $matches->(1, stat($file)) && $matches->(1, lstat($part))
        && sysread($file, $marker, 33) == 32 && $marker eq $tag
        or refuse('PCM handoff reservation changed.');
    defined sysseek($file, 0, 0) && syswrite($file, $data) == length($data)
        or refuse('Cannot write the PCM handoff.');
    # link never replaces an occupied name. The pinned reader accepts only
    # the trailing newline written after both names identify this file.
    $matches->(1, lstat($part)) && link($part, "$base.json")
        && $matches->(2, lstat("$base.json")) && $matches->(2, lstat($part))
        && syswrite($file, "\n") == 1 or refuse('Cannot commit the PCM handoff.');
}
# The job directory supplies no launch credentials. Only the verified child
# receives the random challenge, and only the private instance receives its
# authenticated descriptor. Never forward a PID or path from a control file.
sub pin_pcm {
    my ($directory, $child, $owner, $base, $token) = @_;
    my ($file) = owned_file($directory, 'ready.json', 1, $control_limit, 'Worker readiness');
    return unless $file;
    my $ready = object(bytes($file, $control_limit, 'worker readiness'), 'Worker readiness');
    my $offer = $ready->{pcm_v1};
    ref($offer) eq 'HASH' && equal($ready, {protocol => 1, event => 'ready',
        owner => $owner, pcm_v1 => $offer}) or refuse('Invalid worker readiness.');
    my ($slot, $kind) = (undef, $offer->{kind} // '');
    if ($kind eq 'memfd') {
        my $fd = $offer->{fd};
        defined $fd && $fd =~ /\A[1-9][0-9]{0,8}\z/ && $fd >= 3
            && equal($offer, {kind => 'memfd', fd => 0 + $fd})
            or refuse('Invalid worker descriptor.');
        my $path = "/proc/$child/fd/$fd";
        (readlink($path) // '') eq '/memfd:mcp-reaper-pcm (deleted)'
            && sysopen($slot, $path, O_RDWR | O_NONBLOCK)
            or refuse('Could not pin the worker memfd.');
        # Linux UAPI F_GET_SEALS, F_SEAL_SEAL | SHRINK | GROW.
        my $seals = fcntl($slot, 1034, 0);
        defined $seals && ($seals & 7) == 7 or refuse('The worker memfd is not size sealed.');
    } elsif (equal($offer, {kind => 'disk'})) {
        sysopen($slot, "$base.disk", O_RDWR | O_NONBLOCK | O_NOFOLLOW)
            or refuse('Could not pin the private worker reservation.');
    } else {
        refuse('Invalid PCM transport.');
    }
    my $actual;
    my @meta = stat($slot);
    @meta && S_ISREG($meta[2]) && ($meta[2] & 07777) == 0600 && $meta[4] == $>
        && $meta[3] == ($kind eq 'disk' ? 1 : 0) && $meta[7] == 131162
        && sysread($slot, $actual, 64) == 64 && $actual eq $token
        or refuse('PCM reservation identity mismatch.');
    my $receipt = {owner => $owner, kind => $kind, token => $token};
    if ($kind eq 'memfd') {
        # Keep this exact description alive until the verified child exits.
        @$receipt{qw(pid fd inode)} = ($$, fileno($slot), "$meta[1]");
    }
    publish_handoff($base, $receipt);
    return $slot;
}
sub run_job {
    my ($directory, $lock, $owner) = open_job();
    my ($status, $child, @frozen) = (125);
    my ($launch_problem, $base, $token, $pinned, $failure, $handoff_error);
    my $verified = eval {
        if ($^O eq 'linux') {
            defined $tag && $tag =~ /\A[0-9a-f]{32}\z/ && defined $stage_id
                && $stage_id =~ /\A[0-9]+:[0-9]+\z/ or refuse('Missing launch identity.');
            $base = "$bridge/instances/$owner->{instance_id}/pcm-$tag";
            my ($random, $bytes);
            open($random, '<', '/dev/urandom') && sysread($random, $bytes, 32) == 32
                or refuse('Cannot provision private PCM credentials.');
            $token = unpack('H*', $bytes);
        }
        my ($binary) = verify_installation();
        enter($directory);
        my ($snapshot, $path) = worker_snapshot($binary, \@frozen);
        recheck_generation();
        cancelled($directory, $owner) and refuse('The worker was cancelled before launch.');
        enter($directory);
        # The child retains this same locked open description even if its
        # supervisor exits unexpectedly. The worker checks it against its job.
        fcntl($lock, F_SETFD, 0) or refuse('Could not retain the private worker lock.');
        pipe(my $exec_read, my $exec_write) or refuse('Could not open the worker launch acknowledgement.');
        $child = fork();
        defined $child or refuse('Could not fork the verified worker.');
        if ($child == 0) {
            close($exec_read);
            my $failed_exec = sub {
                syswrite($exec_write, 'x');
                _exit(126);
            };
            sysopen(my $log, 'worker.log', O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_NONBLOCK, 0600)
                or $failed_exec->();
            open(STDOUT, '>&', $log) && open(STDERR, '>&', $log) or $failed_exec->();
            $ENV{MCP_REAPER_PCM_V1} = "$tag:$token" if defined $base;
            exec {$path} $path, 'artifact-worker', '--bridge-dir', $bridge,
                '--job-id', $job, '--lock-fd', fileno($lock) or $failed_exec->();
        }
        close($exec_write);
        # EOF follows exec (the acknowledgement descriptor is close-on-exec)
        # or a failed child exit. Either way the name is no longer needed.
        my $count;
        do { $count = sysread($exec_read, my $ignored, 1); } while !defined $count && $! == EINTR;
        close($exec_read);
        $launch_problem = 'The verified worker executable could not be started.' if $count;
        thaw_snapshot(\@frozen);
        close($install_lock) if $install_lock;
        publish('worker.pid', 'worker.pid.part', "$child\n");
        1;
    };
    if (!defined $child) {
        $failure = $@ || 'The verified worker could not be launched.';
        launch_failure($directory, $owner, $failure);
    } else {
        enter($directory);
        my $cancel_at = !$verified ? clock_gettime(CLOCK_MONOTONIC) : undef;
        my ($term, $kill);
        while (1) {
            my $waited = waitpid($child, WNOHANG);
            if ($waited == $child) {
                $status = $? & 127 ? 128 + ($? & 127) : $? >> 8;
                last;
            }
            if ($waited < 0) {
                next if $! == EINTR;
                refuse('Could not confirm the owned worker exit.');
            }
            my $now = clock_gettime(CLOCK_MONOTONIC);
            $cancel_at = $now if !defined $cancel_at && eval { cancelled($directory, $owner) };
            if ($base && !$pinned && !defined $cancel_at) {
                $pinned = eval { pin_pcm($directory, $child, $owner, $base, $token) };
                if ($@) {
                    $handoff_error = 'corrupt';
                    $launch_problem = 'The private worker PCM handoff failed verification.';
                    $cancel_at = $now;
                }
            }
            if (defined $cancel_at && $now - $cancel_at >= 2 && !$term++) { kill 'TERM', $child; }
            if (defined $cancel_at && $now - $cancel_at >= 4 && !$kill++) { kill 'KILL', $child; }
            sleep(0.1);
        }
        launch_failure($directory, $owner, $launch_problem, $handoff_error) if $launch_problem;
    }
    enter($directory);
    thaw_snapshot(\@frozen);
    if ($base) {
        if (!$pinned) {
            # A failed child may have a more specific terminal error. Read it
            # here with the same bounded no-follow checks as readiness.
            my $reply = eval {
                my ($file) = owned_file($directory, 'error.json', 0, $control_limit, 'Worker error');
                object(bytes($file, $control_limit, 'worker error'), 'Worker error');
            };
            my $code = $handoff_error // (($failure || $launch_problem) ? 'worker_unavailable' : 'worker_lost');
            $reply = {protocol => 1, event => 'error', owner => $owner, code => $code,
                message => 'The verified worker exited before PCM handoff.'}
                if !$reply || $handoff_error || ($reply->{event} // '') ne 'error';
            eval { publish_handoff($base, {failure => $reply}); };
        }
    }
    # Publishing successful wait evidence is the last operation under the job
    # lock. Consumers also require a free lock before settling the reservation.
    publish('worker.exit', 'worker.exit.part', "$status\n");
}

if ($operation eq 'inspect') {
    my $status = eval {
        my (undef, $result) = verify_installation();
        recheck_generation();
        $result;
    };
    if (!$status) {
        my $message = $@ || 'The artifact worker could not be verified.';
        chomp $message;
        $status = {available => JSON::PP::false, code => 'worker_unavailable', message => $message};
    }
    print $json->encode($status), "\n";
} elsif ($operation eq 'run') {
    run_job();
} else {
    refuse('Invalid analysis worker supervisor operation.');
}
]==]

local function parent_directory(path)
    local trimmed_path = strip_separator(path)
    local parent = trimmed_path:match("^(.*)[/\\][^/\\]+$")
    if not parent or parent == "" then return nil end
    return parent .. separator
end

local function source_directory()
    local directory = context.source_directory
    if type(directory) ~= "string" or #directory == 0 or #directory > 4096
        or directory:find("[%z\r\n]") then return nil end
    if directory:sub(-1) ~= "/" and directory:sub(-1) ~= "\\" then
        directory = directory .. separator
    end
    return directory
end

local function worker_manifest_paths(directory)
    local paths = {directory .. worker_manifest_name}
    local parent = parent_directory(directory)
    if parent then paths[#paths + 1] = parent .. worker_manifest_name end
    return paths
end

local function host_target()
    if windows then
        local architecture = (os.getenv("PROCESSOR_ARCHITECTURE") or ""):upper()
        if architecture == "AMD64" then return "x86_64-pc-windows-msvc" end
        if architecture == "ARM64" then return "aarch64-pc-windows-msvc" end
        return nil
    end
    local os_name = host_os()
    local machine = trimmed(run_command("uname -m 2>/dev/null"))
    if not os_name or not machine then return nil end
    if os_name == "Darwin" then
        if machine == "arm64" or machine == "aarch64" then return "aarch64-apple-darwin" end
        if machine == "x86_64" or machine == "amd64" then return "x86_64-apple-darwin" end
    elseif os_name == "Linux" then
        if machine == "x86_64" or machine == "amd64" then return "x86_64-unknown-linux-gnu" end
        if machine == "aarch64" or machine == "arm64" then return "aarch64-unknown-linux-gnu" end
    end
    return nil
end

local function block_frames_for(mode, channels)
    if mode == "legacy_inline" then
        -- Preserve the original cooperative block size exactly.
        return math.min(4096, math.floor(8192 / channels))
    end
    return math.min(max_frame_block, math.floor(max_scalar_block / channels))
end

analysis._block_frames_for = block_frames_for

local function capture_estimate_seconds(frames, channels, mode)
    local block = block_frames_for(mode or "artifact", channels)
    -- One bounded accessor read is scheduled per deferred turn.  The two-slot
    -- backpressure window controls storage/acknowledgement, not capture
    -- throughput: it does not guarantee two completed blocks per interval.
    -- Use the conservative one-block-per-turn budget instead.
    local turns = math.ceil(frames / block)
    return turns * capture_turn_budget_seconds
end

analysis._capture_estimate_seconds = capture_estimate_seconds

-- Presence affects only whether to try the optional worker. It never grants
-- launch authority; the off-thread supervisor validates every launch.
local function worker_manifest_candidate()
    local directory = source_directory()
    if not directory then return nil end
    local resource = current_resource_directory()
    local function comparable(path)
        return windows and path:gsub("\\", "/"):lower() or path
    end
    local paths = resource and comparable(directory) == comparable(resource .. "Scripts/mcp-reaper/")
        and {directory .. worker_manifest_name} or worker_manifest_paths(directory)
    for _, candidate in ipairs(paths) do
        if reaper.file_exists(candidate) then return candidate end
    end
    return nil
end

local function has_worker_candidate()
    if not worker_manifest_candidate() then return false end
    if windows then return host_target() ~= nil end
    return reaper.file_exists("/usr/bin/perl")
end

local supervisor_program_published = false
local function supervisor_program_file()
    local root = store.directory or store.root or context.source_directory
    check(type(root) == "string" and root ~= "", "No private directory is available for the analysis worker supervisor.")
    local path = root .. separator .. "analysis-supervisor.pl"
    if not supervisor_program_published then
        -- POSIX REAPER's ExecProcess does not reliably carry a 25 KB embedded
        -- program through the command line. Keep the trusted verifier in the
        -- private instance directory and launch it by a short path instead.
        if type(store.publish_bytes) == "function" then
            check(store.publish_bytes(path, supervisor_program, #supervisor_program, true),
                "Could not publish the private analysis worker supervisor.")
        end
        supervisor_program_published = true
    end
    return path
end

local function supervisor_command(operation, owner, tag)
    local arguments = {operation, source_directory() or "", current_resource_directory() or "",
        store.bridge_version, tostring(store.artifact_worker_protocol or worker_protocol)}
    if owner then
        arguments[#arguments + 1] = store.root
        arguments[#arguments + 1] = owner.job_id
        arguments[#arguments + 1] = json.encode(owner)
        if tag then arguments[#arguments + 1] = tag end
    end
    for index, argument in ipairs(arguments) do arguments[index] = quote(argument) end
    local invocation
    if operation == "inspect" then
        -- Inspect runs through io.popen, where the long embedded program is
        -- safe. It also lets offline fixtures inspect the verifier without a
        -- writable production store directory.
        invocation = "/usr/bin/env -i PATH=/usr/bin:/bin /usr/bin/perl -e " .. quote(supervisor_program)
            .. " -- " .. table.concat(arguments, " ")
    else
        invocation = "/usr/bin/env -i PATH=/usr/bin:/bin /usr/bin/perl " .. quote(supervisor_program_file())
            .. " " .. table.concat(arguments, " ")
    end
    return invocation
end

local function windows_supervisor_command(owner, yield_step)
    local win = assert(store.windows)
    local target = host_target()
    check(target, "The analysis worker does not support this host architecture.")
    local source = assert(source_directory())
    local module = assert(debug.getinfo(1, "S").source:match("^@(.*[/\\])"))
    local program = dofile(module .. "mcp_reaper_windows_worker.lua")
    local path = owner and (store.worker_directory(owner.job_id) .. separator .. "worker.ps1")
        or (store.directory .. separator .. "worker-inspect.ps1")
    local machine = target:find("aarch64", 1, true) and 43620 or 34404
    -- Windows PowerShell 5.1 otherwise decodes -File using the ANSI code page.
    local script = "\239\187\191$ErrorActionPreference='Stop'\n"
        .. "$Operation=" .. win.literal(owner and "run" or "inspect") .. "\n"
        .. "$BridgeInput=" .. win.literal(store.root) .. "\n"
        .. "$Job=" .. win.literal(owner and owner.job_id or "") .. "\n"
        .. "$OwnerInput=" .. win.literal(owner and json.encode(owner) or "") .. "\n"
        .. "$SourceInput=" .. win.literal(source) .. "\n"
        .. "$ResourceInput=" .. win.literal(current_resource_directory() or "") .. "\n"
        .. "$Version=" .. win.literal(store.bridge_version) .. "\n"
        .. "$Protocol=" .. tostring(store.artifact_worker_protocol or worker_protocol) .. "\n"
        .. "$Target=" .. win.literal(target) .. "\n"
        .. "$Machine=" .. tostring(machine) .. "\n"
        .. win.files .. program
    check(store.publish_bytes(path, script, 64 * 1024, true),
        "Could not publish the private Windows worker supervisor.")
    return win.command(path, script, yield_step), path
end

analysis._windows_supervisor_command = windows_supervisor_command

-- Private provisioning diagnostic, not used for admission or launch.
function analysis._worker_status()
    if windows then
        if has_worker_candidate() and type(reaper.ExecProcess) == "function" then
            local command, path = windows_supervisor_command()
            local reply = reaper.ExecProcess(command, 10000)
            os.remove(path)
            local ok, status = pcall(json.decode, reply and reply:match("^[^\r\n]*\r?\n(.*)$") or "")
            if ok and json.is_object(status) then return status end
        end
        return {available = false, code = "worker_unavailable",
            message = "No verified Windows artifact worker manifest is available."}
    end
    local result = run_command(supervisor_command("inspect") .. " 2>/dev/null")
    local ok, status = pcall(json.decode, result or "")
    if ok and json.is_object(status) then return status end
    return {available = false, code = "worker_unavailable",
        message = "The POSIX artifact worker verifier is unavailable."}
end

analysis._host_target = host_target

local function accessor_options(project, args)
    check((args.take_guid ~= nil) ~= (args.track_guid ~= nil), "Provide one track or take GUID.")
    if args.take_guid then
        local take = common.guid and analysis.resolve_take(project, args.take_guid)
        check(take, "Take GUID was not found in the project.")
        check(not reaper.TakeIsMIDI(take) and reaper.GetMediaItemTake_Source(take),
            "An audio accessor requires a sampled-audio take.")
        return reaper.CreateTakeAudioAccessor, take, "take"
    end
    local track = common.resolve(project, args.track_guid)
    check(track ~= reaper.GetMasterTrack(project), "The master track cannot provide a track accessor fixture.")
    return reaper.CreateTrackAudioAccessor, track, "track"
end

function analysis.resolve_take(project, guid)
    local expected = common.guid(guid)
    local found
    for index = 0, reaper.CountMediaItems(project) - 1 do
        local object = reaper.GetMediaItem(project, index)
        for take_index = 0, reaper.CountTakes(object) - 1 do
            local take = reaper.GetTake(object, take_index)
            local ok, actual = reaper.GetSetMediaItemTakeInfo_String(take, "GUID", "", false)
            if ok and actual:upper() == expected then
                check(not found, "Take GUID is ambiguous in the project.")
                found = take
            end
        end
    end
    return found
end

local function bounds(accessor)
    local start = reaper.GetAudioAccessorStartTime(accessor)
    local finish = reaper.GetAudioAccessorEndTime(accessor)
    check(common.finite(start) and common.finite(finish) and finish >= start,
        "REAPER did not return valid audio accessor bounds.")
    return start, finish
end

local function validate_rate_channels(args)
    check(integer(args.sample_rate, 8000, 192000), "sample_rate must be from 8000 through 192000 Hz.")
    check(integer(args.channels, 1, 8), "channels must be from 1 through 8.")
end

local function sample_block(accessor, buffer, start, frames, rate, channels)
    buffer.clear()
    local status = reaper.GetAudioAccessorSamples(accessor, rate, channels, start, frames, buffer)
    check(status == 0 or status == 1, "REAPER could not read audio accessor samples.")
    return buffer.table(1, frames * channels), status == 1
end

local function checked_revision(project, revision)
    local ok, problem = pcall(common.check_revision, project, revision, true)
    if not ok then
        raise("source_changed", "The project revision changed during analysis: " .. tostring(problem))
    end
end

local function checked_accessor(accessor)
    if reaper.AudioAccessorStateChanged(accessor) then
        raise("source_changed", "Audio accessor state changed during analysis.")
    end
end

analysis._checked_revision = checked_revision
analysis._checked_accessor = checked_accessor

-- Pure admission plan: no native call and therefore no project revision side
-- effect. The accessor is created only after job admission in prepare().
function analysis.plan(source)
    check(json.is_object(source) and json.is_object(source.source), "Invalid waveform source.")
    check(source.source.track_guid ~= nil or source.source.take_guid ~= nil,
        "Provide one track or take GUID.")
    check((source.source.take_guid ~= nil and source.source.origin == "take_accessor_seconds")
        or (source.source.track_guid ~= nil and source.source.origin == "project_seconds"),
        "The waveform source origin does not match its track or take coordinate.")
    validate_rate_channels({sample_rate = source.sample_rate_hz, channels = source.channels})
    check(integer(source.frame_count, 1, max_frames), "frame_count must be from 1 through 33554432.")
    check(integer(source.bins, 1, max_bins), "bins must be from 1 through 65536.")
    check(source.bins <= source.frame_count, "bins cannot exceed the captured frame count.")
    check(common.finite(source.start_seconds), "start_seconds must be finite.")
    local capture_bytes = 8 * source.frame_count * source.channels
    if capture_bytes > max_capture_bytes then
        raise("limit", "The waveform capture exceeds the 268435456-byte managed limit.")
    end
    local waveform_bytes = 8 * source.bins * source.channels
    if capture_bytes + waveform_bytes > max_capture_bytes then
        raise("limit",
            "The waveform capture and published bins exceed the combined 268435456-byte reservation limit.")
    end
    -- Bounded one-block-per-turn capture cannot exceed the job deadline.  Model
    -- the bridge's deferred-turn budget conservatively and reserve time for
    -- final DSP, hashing and publication rather than advertising an impossible
    -- maximum capture.
    local estimate = capture_estimate_seconds(source.frame_count, source.channels, "artifact")
    if estimate > max_analysis_capture_seconds then
        raise("limit", string.format(
            "The waveform capture is too large for the 600-second job deadline "
                .. "(estimated %.1f capture seconds, %.1f allowed).", estimate, max_analysis_capture_seconds))
    end
    return {
        take_guid = source.source.take_guid, track_guid = source.source.track_guid,
        origin = source.source.origin, start_seconds = source.start_seconds,
        frame_count = source.frame_count, sample_rate = source.sample_rate_hz,
        channels = source.channels, bins = source.bins, byte_count = waveform_bytes,
        waveform_bytes = waveform_bytes, capture_bytes = capture_bytes,
        reserved_bytes = capture_bytes + waveform_bytes,
        estimated_capture_seconds = estimate,
        format = {
            kind = "waveform_minmax_f32le", frame_count = source.frame_count,
            sample_rate_hz = source.sample_rate_hz, channels = source.channels,
            bins = source.bins, signal_stage = "pre_fx",
            source = {track_guid = source.source.track_guid,
                take_guid = source.source.take_guid, origin = source.source.origin},
            start_seconds = source.start_seconds,
        },
    }
end

-- Bind the immutable plan to the live project without creating an accessor.
-- Accessor creation/destruction and bounds checks happen in capture() so the
-- caller revision is never disturbed before job admission.
function analysis.prepare(project, input)
    local plan = input.source and analysis.plan(input) or input
    check(json.is_object(plan) and json.is_object(plan.format), "Invalid waveform plan.")
    plan.kind = plan.take_guid and "take" or "track"
    plan.revision = common.project_revision(project)
    plan.format.revision = plan.revision
    return plan
end

function analysis.should_use_worker(args, target)
    if not (integer(args.sample_rate, 8000, 192000) and integer(args.channels, 1, 8)) then return false end
    local frames, accessor
    local ok = pcall(function()
        local project = context.target_project(target)
        local create, object = accessor_options(project.pointer, args)
        local created = create(object)
        check(created, "REAPER could not create the audio accessor.")
        accessor = created
        local bounds_ok, first, last = pcall(bounds, created)
        if not bounds_ok then error(first, 0) end
        local start = args.start_seconds == nil and first or args.start_seconds
        local finish = args.end_seconds == nil and last or args.end_seconds
        if not (common.finite(start) and common.finite(finish) and finish >= start) then return end
        frames = math.floor((finish - start) * args.sample_rate + 1e-8)
        local scalar = frames * args.channels
        if not (scalar > 65536 and scalar <= 8000000 and frames >= 1) then frames = nil end
    end)
    if accessor then pcall(reaper.DestroyAudioAccessor, accessor) end
    return ok and frames ~= nil
end

local recovered_workers, stopping, maintenance_scheduled
local next_maintenance = 0

local function release_worker_slot(record)
    if record.reserved then
        record.reserved = false
        active_workers = active_workers - 1
    end
end

local function record_owner(job_id, directory)
    local function matching_owner(name, event)
        local record = store.read_private_record(directory .. separator .. name, control_limit)
        local owner = record and record.owner
        if record and record.protocol == worker_protocol and record.event == event
            and json.is_object(owner) and owner.instance_id == context.instance_id and owner.job_id == job_id
            and store.is_id(owner.session_id) and store.is_id(owner.project_id) then return owner end
    end
    return matching_owner("request.json", "capture")
        or matching_owner("worker-cleanup.json", "cleanup_confirmed")
end

local function recover_workers()
    if recovered_workers then return true end
    local state, entries = store.scoped_inventory(store.artifact_workers_directory, 4096)
    if state ~= "absent" and state ~= "readable" then return false end
    for job_id in pairs(entries or {}) do
        if job_id:sub(1, 33) == context.instance_id .. "-" and store.is_id(job_id:sub(34)) then
            active_worker_records[job_id] = {
                directory = store.worker_directory(job_id), reserved = true, cleanup_pending = true,
            }
            active_workers = active_workers + 1
        end
    end
    recovered_workers = true
    return true
end

local function worker_exited(job_id, record)
    if record.exit_confirmed then return true end
    if not reaper.file_exists(record.directory .. separator .. "worker.exit")
        and not reaper.file_exists(record.directory .. separator .. "worker-cleanup.json") then
        return false
    end
    record.owner = record.owner or record_owner(job_id, record.directory)
    if not record.owner then return false end
    local ok, confirmed = pcall(store.worker_exit_confirmed, job_id, record.owner)
    if not ok or confirmed ~= true then return false end
    record.exit_confirmed = true
    release_worker_slot(record)
    return true
end

local function sweep_confirmed_worker(job_id, record)
    if not record or (not record.unlaunched and not worker_exited(job_id, record)) then
        return false, "The artifact worker exit is not confirmed."
    end
    local ok, removed, reason = pcall(store.remove_worker_directory, job_id, record.owner, record.unlaunched)
    if ok and removed == true then
        active_worker_records[job_id] = nil
        return true
    end
    record.cleanup_reason = tostring(ok and reason or removed)
    return false, record.cleanup_reason
end

local maintenance_cursor
local function maintain_workers(now)
    if now < next_maintenance then return end
    next_maintenance = now + 0.25
    local pending = {}
    for job_id, record in pairs(active_worker_records) do
        if record.cleanup_pending then pending[#pending + 1] = job_id end
    end
    table.sort(pending)
    if #pending == 0 then return end
    local index = 1
    if maintenance_cursor then
        while pending[index] and pending[index] <= maintenance_cursor do index = index + 1 end
        if not pending[index] then index = 1 end
    end
    -- Probe at most two pending reservations in a turn, independently of
    -- whether file cleanup is possible. Only one full cleanup is retried.
    local clean
    for offset = 0, math.min(2, #pending) - 1 do
        local job_id = pending[(index + offset - 1) % #pending + 1]
        local record = active_worker_records[job_id]
        if record.unlaunched or worker_exited(job_id, record) then clean = clean or job_id end
        maintenance_cursor = job_id
    end
    if clean then
        maintenance_cursor = clean
        sweep_confirmed_worker(clean, active_worker_records[clean])
    end
end

local function schedule_maintenance()
    if stopping or maintenance_scheduled or type(reaper.defer) ~= "function" then return end
    maintenance_scheduled = true
    local function tick()
        if not stopping then
            maintain_workers(reaper.time_precise())
            for _, record in pairs(active_worker_records) do
                if record.cleanup_pending then reaper.defer(tick); return end
            end
        end
        maintenance_scheduled = false
    end
    reaper.defer(tick)
end

local function finish_worker(job_id, record)
    record.cleanup_pending = true
    local removed, reason = sweep_confirmed_worker(job_id, record)
    if not removed then schedule_maintenance() end
    return removed, reason
end

local function check_wait(mcp, deadline_at, message)
    local cancelled, state = mcp.cancelled()
    if state == "expired" or (deadline_at and reaper.time_precise() >= deadline_at) then
        raise("deadline", message)
    elseif cancelled then
        raise("cancelled", "The analysis job was cancelled.")
    end
end

local function acquire_worker_slot(mcp, owner, mode, deadline_at)
    while true do
        check_wait(mcp, deadline_at, "No analysis worker slot became available before the job deadline.")
        if recover_workers() then
            maintain_workers(reaper.time_precise())
            if next(active_worker_records) then schedule_maintenance() end
            if active_workers < max_worker_slots then break end
        end
        if mode ~= "legacy_inline" then
            raise("quota", "The bridge already has two active or unconfirmed analysis workers.")
        end
        mcp.sleep(0.1, nil, "Waiting for an analysis worker slot")
    end
    check(not active_worker_records[owner.job_id], "The analysis worker job already has a reservation.")
    local record = {owner = owner, reserved = true}
    active_worker_records[owner.job_id] = record
    active_workers = active_workers + 1
    return record
end

analysis._active_workers = function() return active_workers end
analysis._sweep_confirmed_worker = function(id) return sweep_confirmed_worker(id, active_worker_records[id]) end

function analysis.shutdown()
    stopping = true
    local count = 0
    for _, record in pairs(active_worker_records) do
        if record.reserved and record.directory and record.owner then
            pcall(store.publish_control, record.directory, "cancel.json", {
                protocol = worker_protocol, event = "cancel", owner = record.owner,
            })
            count = count + 1
        end
    end
    return count
end

-- The runtime global hook runs before live-job lost finalization and covers
-- worker records that are no longer reachable through live_jobs.  It only
-- requests cancellation; it never asserts that a worker has exited.
if runtime and type(runtime.register_global_shutdown_hook) == "function" then
    pcall(runtime.register_global_shutdown_hook, function() analysis.shutdown() end)
end

function analysis._active_worker_records()
    local copy = {}
    for job_id, record in pairs(active_worker_records) do copy[job_id] = record end
    return copy
end

function analysis.active_worker_count()
    return active_workers
end

function analysis.has_active_workers()
    return active_workers > 0
end

local function register_worker_shutdown(mcp, directory, owner, completed)
    local function request_cancel()
        if completed() then return true end
        pcall(store.publish_control, directory, "cancel.json", {
            protocol = worker_protocol, event = "cancel", owner = owner,
        })
    end
    if type(mcp.register_shutdown_hook) == "function" then
        mcp.register_shutdown_hook(request_cancel)
        return "shutdown_hook"
    elseif type(mcp.on_shutdown) == "function" then
        mcp.on_shutdown(request_cancel)
        return "shutdown_hook"
    elseif type(mcp.finally) == "function" then
        mcp.finally(request_cancel)
        return "finalizer"
    end
end

analysis._register_worker_shutdown = register_worker_shutdown

local function file_size(path)
    local file = io.open(path, "rb")
    if not file then return nil end
    local size = file:seek("end")
    file:close()
    return size
end

local function control(directory, name)
    return store.read_control(directory, name)
end

local function cancel_worker(mcp, directory)
    local owner = mcp.artifact_owner
    local record = active_worker_records[owner.job_id]
    if not record then return false end
    if record.cancel_attempted then return worker_exited(owner.job_id, record) end
    record.cancel_attempted = true
    pcall(store.publish_control, directory, "cancel.json", {
        protocol = worker_protocol, event = "cancel", owner = owner,
    })
    local deadline = reaper.time_precise() + worker_cancel_grace
    while reaper.time_precise() < deadline do
        if worker_exited(owner.job_id, record) then return true end
        mcp.sleep(0.1)
    end
    return worker_exited(owner.job_id, record)
end

analysis._cancel_worker = function(mcp, directory) return cancel_worker(mcp, directory) end
analysis._worker_graces = {cancel = worker_cancel_grace, completion = worker_completion_grace}

local function cancel_confirmed(mcp, directory, message)
    local confirmed = cancel_worker(mcp, directory)
    if not confirmed then
        if mcp.artifact_cancel_unconfirmed then
            mcp.artifact_cancel_unconfirmed("The artifact worker exit was not confirmed after cancellation.")
        end
        raise("worker_lost", "The artifact worker did not confirm its exit after cancellation.")
    end
    raise("cancelled", message)
end

local function deadline_stop(mcp, directory)
    if not cancel_worker(mcp, directory) then
        raise("worker_lost", "The analysis worker safety deadline elapsed and its exit is unconfirmed.")
    end
    raise("deadline", "The analysis worker exceeded its internal safety deadline.")
end

-- Match crates/analysis/src/pcm.rs. Pin one unbuffered handle for the entire
-- capture so worker death or descriptor reuse cannot redirect later writes.
local pcm_header, pcm_slot = 64, 13 + 8192 * 8
-- Only the instance-private supervisor receipt supplies these fields. The
-- worker PID and job ready record are never opened by the Linux producer.
local function open_pcm(mcp, base, offer, owner)
    check(not windows and json.is_object(offer) and json.is_object(offer.owner)
        and offer.owner.instance_id == owner.instance_id and offer.owner.session_id == owner.session_id
        and offer.owner.project_id == owner.project_id and offer.owner.job_id == owner.job_id,
        "PCM launch owner mismatch.")
    local pid, fd, token = offer.pid, offer.fd, offer.token
    check(type(token) == "string" and #token == pcm_header and token:match("^[0-9a-f]+$"),
        "Invalid PCM credential.")
    local allowed = {owner = true, kind = true, token = true}
    local path, info
    if offer.kind == "memfd" then
        check(math.type(pid) == "integer" and pid > 0 and pid <= 4194304
            and math.type(fd) == "integer" and fd >= 3 and fd < 2147483647
            and type(offer.inode) == "string" and offer.inode:match("^[1-9]%d*$"),
            "Invalid pinned PCM descriptor.")
        allowed.pid, allowed.fd, allowed.inode = true, true, true
        path = "/proc/" .. pid .. "/fd/" .. fd
        info = "/proc/" .. pid .. "/fdinfo/" .. fd
    elseif offer.kind == "disk" then
        path = base .. ".disk"
    else
        raise("corrupt", "Unknown PCM transport.")
    end
    for key in pairs(offer) do check(allowed[key], "Unknown PCM receipt field.") end
    local function verify_inode()
        if not info then return end
        local metadata = io.open(info, "rb")
        check(metadata, "Cannot verify the pinned PCM descriptor.")
        local bytes = metadata:read(4096)
        check(metadata:close() and bytes and bytes:match("\nino:%s*(%d+)\n") == offer.inode,
            "PCM inode mismatch.")
    end
    verify_inode()
    local file
    mcp.finally(function() if io.type(file) == "file" then file:close() end end)
    file = io.open(path, "r+b")
    check(file, "Cannot open the authenticated PCM reservation.")
    if not (file:setvbuf("no") and file:seek("end") == pcm_header + 2 * pcm_slot
        and file:seek("set", 0) and file:read(pcm_header) == token) then
        file:close()
        raise("corrupt", "PCM descriptor identity mismatch.")
    end
    verify_inode()
    return file
end

local function pcm_state(file, sequence)
    local base = pcm_header + sequence % 2 * pcm_slot
    check(file:seek("set", base), "Could not seek PCM slot.")
    local state = file:read(1)
    check(state, "Could not read PCM slot.")
    return state, base
end

local function publish_pcm(file, sequence, bytes)
    local state, base = pcm_state(file, sequence)
    check(state == (sequence < 2 and "\0" or "\2") and #bytes > 0 and #bytes <= pcm_slot - 13,
        "Invalid PCM slot reuse or length.")
    -- Commit separately, only after the complete payload is visible.
    check(file:seek("set", base + 1) and file:write(string.pack("<I8I4", sequence, #bytes), bytes)
        and file:flush() and file:seek("set", base) and file:write("\1") and file:flush(),
        "Could not publish PCM slot.")
end

local validate_error_message
local function wait_ready(mcp, directory, owner, hard_deadline_at, tag, stage)
    local deadline = math.min(reaper.time_precise() + worker_start_timeout, hard_deadline_at)
    while reaper.time_precise() < deadline do
        local _, state = mcp.cancelled()
        if state == "expired" then deadline_stop(mcp, directory) end
        if state then
            cancel_confirmed(mcp, directory, "The artifact analysis job was cancelled.")
        end
        if tag then
            local name = "pcm-" .. tag
            check(stage:seek("set", 0), "Cannot seek the pinned PCM handoff.")
            local bytes = stage:read(control_limit + 1)
            check(bytes and #bytes <= control_limit, "Invalid PCM handoff length.")
            if bytes:sub(-1) == "\n" then
                local receipt = json.decode(bytes)
                check(json.is_object(receipt), "Invalid PCM handoff.")
                if receipt.failure ~= nil then
                    local code, message = validate_error_message(receipt.failure, owner)
                    raise(code, message)
                end
                return open_pcm(mcp, store.directory .. "/" .. name, receipt, owner)
            end
        else
            local ready = control(directory, "ready.json")
            if ready then
                check(ready.protocol == 1 and ready.event == "ready" and json.is_object(ready.owner)
                    and ready.pcm_v1 == nil, "The artifact worker published an invalid ready message.")
                check(ready.owner.instance_id == owner.instance_id and ready.owner.session_id == owner.session_id
                    and ready.owner.project_id == owner.project_id and ready.owner.job_id == owner.job_id,
                    "The artifact worker ready message belongs to a different owner.")
                return nil
            end
        end
        if not tag then
            local failure = control(directory, "error.json")
            if failure then
                local code, message = validate_error_message(failure, owner)
                raise(code, message)
            end
            if reaper.file_exists(directory .. separator .. "worker.exit") then
                raise("worker_lost", "The artifact worker exited before readiness was confirmed.")
            end
        end
        mcp.sleep(0.1, nil, "Waiting for the analysis worker")
    end
    if reaper.time_precise() >= hard_deadline_at then deadline_stop(mcp, directory) end
    cancel_worker(mcp, directory)
    raise("worker_lost", "The artifact worker did not publish ready.json within ten seconds.")
end
analysis._wait_ready = wait_ready

local pack_chunk_size = 64
local pack_chunk_format = "<" .. string.rep("d", pack_chunk_size)

local function pack_block(samples)
    local parts = {}
    for index = 1, #samples do
        local sample = samples[index]
        check(common.finite(sample) and math.abs(sample) <= 3.4028234663852886e38,
            "Audio accessor returned a nonfinite or float32-overflow sample.")
    end
    for first = 1, #samples, pack_chunk_size do
        local last = math.min(first + pack_chunk_size - 1, #samples)
        local count = last - first + 1
        local format = count == pack_chunk_size and pack_chunk_format or "<" .. string.rep("d", count)
        parts[#parts + 1] = string.pack(format, table.unpack(samples, first, last))
    end
    return table.concat(parts)
end

analysis._pack_block = pack_block

local function acknowledge(directory, outstanding, pcm)
    local remaining = {}
    for _, sequence in ipairs(outstanding) do
        local pending
        if pcm then
            local state = pcm_state(pcm, sequence)
            check(state == "\1" or state == "\2", "Invalid PCM acknowledgement.")
            if state == "\2" then
                check(pcm:read(8) == string.pack("<I8", sequence), "Stale PCM acknowledgement.")
            end
            pending = state == "\1" or #remaining > 0
        else
            pending = reaper.file_exists(directory .. separator .. "block-" .. sequence .. ".pcm")
        end
        if pending then
            remaining[#remaining + 1] = sequence
        end
    end
    return remaining
end

function analysis._interval_fits(first, last, start, frames, rate)
    local origin = math.floor((start - first) * rate + 1e-8)
    return origin >= 0 and origin + frames <= (last - first) * rate + 1e-8
end

local function validate_progress_message(progress, owner, last_sequence)
    if not json.is_object(progress) then
        raise("corrupt", "The artifact worker progress message must be an object.")
    end
    local fields = {protocol = true, event = true, owner = true, frame_count = true, sequence = true}
    local count, expected = 0, 0
    for key in pairs(progress) do
        count = count + 1
        if not fields[key] then
            raise("corrupt", "The artifact worker progress message has an unknown field.")
        end
    end
    for key in pairs(fields) do
        expected = expected + 1
        if progress[key] == nil then
            raise("corrupt", "The artifact worker progress message is missing a field.")
        end
    end
    if count ~= expected or progress.protocol ~= worker_protocol or progress.event ~= "progress" then
        raise("corrupt", "The artifact worker published an invalid progress protocol or event.")
    end
    local progress_owner = progress.owner
    if not json.is_object(progress_owner)
        or progress_owner.instance_id ~= owner.instance_id
        or progress_owner.session_id ~= owner.session_id
        or progress_owner.project_id ~= owner.project_id
        or progress_owner.job_id ~= owner.job_id then
        raise("corrupt", "The artifact worker progress message belongs to a different owner.")
    end
    if not integer(progress.sequence, 1, 9007199254740991)
        or not integer(progress.frame_count, 0, max_frames) then
        raise("corrupt", "The artifact worker progress message has invalid counts.")
    end
    if last_sequence and progress.sequence < last_sequence then
        raise("corrupt", "The artifact worker progress sequence moved backwards.")
    end
    return progress.sequence
end

analysis._validate_progress_message = validate_progress_message

local function worker_progress_heartbeat(state, progress, owner, now, mcp, directory, hard_deadline_at)
    if hard_deadline_at and now >= hard_deadline_at then
        deadline_stop(mcp, directory)
    end
    if progress then
        local sequence = validate_progress_message(progress, owner, state.last_sequence)
        if not state.last_sequence or sequence > state.last_sequence then
            state.last_sequence = sequence
            state.changed = now
        end
    end
    if now - state.changed > worker_heartbeat_timeout then
        if not cancel_worker(mcp, directory) then
            raise("worker_lost", "The analysis worker heartbeat stopped and its exit is unconfirmed.")
        end
        raise("worker_lost", "The analysis worker heartbeat stopped for ten seconds during capture.")
    end
end

analysis._worker_progress_heartbeat = worker_progress_heartbeat

local function open_capture(project, mcp, prepared, mode)
    local destroyed = false
    local block_frames = block_frames_for(mode, prepared.channels)
    check(block_frames >= 1, "The channel count cannot form a bounded capture block.")
    local accessor, buffer, first, last, accessor_revision = mcp.main(function()
        -- Recheck the caller/plan revision immediately before the accessor is
        -- created. The revision read after creation is safe to adopt because
        -- REAPER cannot interleave an external edit within this main callback.
        checked_revision(project, prepared.revision)
        local options_ok, create, object = pcall(accessor_options, project, {
            take_guid = prepared.take_guid, track_guid = prepared.track_guid,
        })
        if not options_ok then
            raise("source_changed", "The analysis source is no longer available: " .. tostring(create))
        end
        local created_ok, created = pcall(create, object)
        if not created_ok or not created then
            raise("source_changed", "REAPER could not create the audio accessor for the current source.")
        end
        mcp.finally(function()
            if not destroyed then reaper.DestroyAudioAccessor(created) end
        end)
        local bounds_ok, begin_time, end_time = pcall(bounds, created)
        if not bounds_ok then
            raise("source_changed", "The audio accessor bounds changed during analysis.")
        end
        local revision_after = common.project_revision(project)
        local block = reaper.new_array(math.min(prepared.frame_count, block_frames) * prepared.channels)
        return created, block, begin_time, end_time, revision_after
    end)
    if accessor_revision ~= prepared.revision then
        -- Some host providers advance the state counter on accessor creation.
        -- The post-creation snapshot is the immutable capture revision for both
        -- legacy-inline and artifact worker modes.
        prepared.revision = accessor_revision
        prepared.format.revision = accessor_revision
    end
    local frames, rate, channels = prepared.frame_count, prepared.sample_rate, prepared.channels
    local start = prepared.start_seconds
    if not analysis._interval_fits(first, last, start, frames, rate) then
        raise("source_changed", "The analysis interval no longer fits the audio accessor.")
    end
    local function read_block(processed, count)
        return mcp.main(function()
            checked_revision(project, prepared.revision)
            checked_accessor(accessor)
            local sample_ok, values, audio = pcall(
                sample_block, accessor, buffer, start + processed / rate, count, rate, channels)
            if not sample_ok then
                raise("source_changed", "Audio accessor sampling failed: " .. tostring(values))
            end
            return values, audio
        end)
    end
    local function close()
        mcp.main(function()
            checked_accessor(accessor)
            checked_revision(project, prepared.revision)
            reaper.DestroyAudioAccessor(accessor)
            destroyed = true
        end)
    end
    return block_frames, read_block, close
end

local function capture(project, mcp, directory, owner, prepared, mode, hard_deadline_at, pcm)
    local block_frames, read_block, close = open_capture(project, mcp, prepared, mode)
    local frames, channels = prepared.frame_count, prepared.channels
    local processed, sequence, audio_blocks = 0, 0, 0
    local outstanding = {}
    local next_capture_progress = 0
    local progress_state = {last_sequence = nil, changed = reaper.time_precise()}
    local next_poll = progress_state.changed
    local function check_capture_turn()
        local now = reaper.time_precise()
        local progress
        if now >= next_poll then
            progress = control(directory, "progress.json")
            next_poll = now + 0.1
        end
        worker_progress_heartbeat(progress_state, progress, owner,
            reaper.time_precise(), mcp, directory, hard_deadline_at)
        local _, state = mcp.cancelled()
        if state then
            cancel_confirmed(mcp, directory, "The artifact analysis job was cancelled during capture.")
        end
        if reaper.file_exists(directory .. separator .. "worker.exit") then
            raise("worker_lost", "The artifact worker exited during capture.")
        end
        outstanding = acknowledge(directory, outstanding, pcm)
    end
    while processed < frames do
        check_capture_turn()
        if #outstanding >= max_queue_blocks then
            mcp.sleep(0.01)
        else
            local count = math.min(block_frames, frames - processed)
            local samples, has_audio = read_block(processed, count)
            if has_audio then audio_blocks = audio_blocks + 1 end
            local bytes = pack_block(samples)
            check(#bytes == count * channels * 8, "The captured block has the wrong byte count.")
            if pcm then
                publish_pcm(pcm, sequence, bytes)
            elseif store.fast_mode and store.fast_mode() then
                local ok, failure = store.write_worker_pcm(directory, sequence, owner, bytes)
                check(ok, failure or "Could not durably publish a private analysis block.")
            else
                local part = directory .. separator .. "block-" .. sequence .. ".part"
                local destination = directory .. separator .. "block-" .. sequence .. ".pcm"
                -- The supervised POSIX worker reserves two empty 0600 slots
                -- and replenishes each one before acknowledging consumption.
                local file, failure = io.open(part, windows and "wb" or "r+b")
                check(file, failure or "Could not open a private analysis block.")
                if not windows and file:seek("end") ~= 0 then
                    file:close()
                    raise("io", "Could not secure the analysis block before writing.")
                end
                check(file:write(bytes), "Could not write a private analysis block.")
                check(file:close(), "Could not close a private analysis block.")
                check(os.rename(part, destination), "Could not publish a private analysis block.")
            end
            outstanding[#outstanding + 1] = sequence
            sequence, processed = sequence + 1, processed + count
            local now = reaper.time_precise()
            if processed < frames and now >= next_capture_progress then
                (mcp.capture_progress or mcp.progress)(processed / frames, "Capturing pre-FX audio")
                next_capture_progress = now + 0.25
            end
        end
    end
    local deadline = reaper.time_precise() + 10
    local final_message = "Waiting for the final analysis blocks"
    local reported_by_sleep = false
    while #outstanding > 0 and reaper.time_precise() < deadline do
        check_capture_turn()
        if #outstanding > 0 then
            if mcp.capture_progress then
                mcp.capture_progress(1, final_message)
                mcp.sleep(0.05)
            else
                mcp.sleep(0.05, 1, final_message)
                reported_by_sleep = true
            end
        end
    end
    check(#outstanding == 0, "The artifact worker did not acknowledge every capture block.")
    -- A fast consumer can drain the last block on the first check, without
    -- a sleep or even an earlier fractional update for a one-block capture.
    if not reported_by_sleep then (mcp.capture_progress or mcp.progress)(1, final_message) end
    if mcp.flush_capture_progress then
        check(mcp.flush_capture_progress(), "Could not commit capture progress before sealing.")
    end
    if pcm then check(pcm:close(), "Could not close PCM slots.") end
    close()
    check(store.publish_control(directory, "sealed.json", {
        protocol = 1, event = "sealed", owner = owner,
        byte_count = frames * channels * 8, frame_count = frames,
    }), "Could not publish the private sealed capture message.")
    return audio_blocks
end

analysis._capture = capture

local function exact_fields(value, fields, what)
    local count, expected = 0, 0
    for key in pairs(value) do
        count = count + 1
        if not fields[key] then
            raise("corrupt", what .. " contains an unknown field: " .. tostring(key))
        end
    end
    for key in pairs(fields) do
        expected = expected + 1
        if value[key] == nil then raise("corrupt", what .. " is missing field: " .. key) end
    end
    if count ~= expected then
        raise("corrupt", what .. " has an invalid field set.")
    end
end

local function message_owner(value, expected, what)
    if not json.is_object(value) then
        raise("corrupt", what .. " owner must be an object.")
    end
    exact_fields(value, {instance_id = true, session_id = true, project_id = true, job_id = true},
        what .. " owner")
    if value.instance_id ~= expected.instance_id or value.session_id ~= expected.session_id
        or value.project_id ~= expected.project_id or value.job_id ~= expected.job_id then
        raise("corrupt", what .. " belongs to a different owner.")
    end
end

local function validate_finished_message(finished, owner, expected_bytes, channels)
    if not json.is_object(finished) then
        raise("corrupt", "The artifact worker finished message must be an object.")
    end
    exact_fields(finished,
        {protocol = true, event = true, owner = true, byte_count = true, sha256 = true, metrics = true},
        "finished message")
    if finished.protocol ~= worker_protocol or finished.event ~= "finished" then
        raise("corrupt", "The artifact worker published an invalid finished protocol or event.")
    end
    message_owner(finished.owner, owner, "finished message")
    if finished.byte_count ~= expected_bytes then
        raise("corrupt", "The artifact worker returned the wrong waveform size.")
    end
    if type(finished.sha256) ~= "string" or #finished.sha256 ~= 64
        or finished.sha256:find("[^0-9a-f]") then
        raise("corrupt", "The artifact worker returned an invalid digest.")
    end
    if not json.is_array(finished.metrics) or #finished.metrics ~= channels then
        raise("corrupt", "The artifact worker metric count does not match the capture channels.")
    end
    for channel, metric in ipairs(finished.metrics) do
        if not json.is_object(metric) then
            raise("corrupt", "The artifact worker returned invalid metrics.")
        end
        exact_fields(metric,
            {peak = true, rms = true, dc_offset = true, clipped_samples = true},
            "metric row " .. channel)
        if not (common.finite(metric.peak) and metric.peak >= 0
            and common.finite(metric.rms) and metric.rms >= 0
            and common.finite(metric.dc_offset)
            and integer(metric.clipped_samples, 0, max_frames)) then
            raise("corrupt", "The artifact worker returned invalid channel metrics.")
        end
    end
    return finished
end

validate_error_message = function(failure, owner)
    if not json.is_object(failure) then
        raise("corrupt", "The artifact worker error message must be an object.")
    end
    exact_fields(failure, {protocol = true, event = true, owner = true, code = true, message = true},
        "error message")
    if failure.protocol ~= worker_protocol or failure.event ~= "error" then
        raise("corrupt", "The artifact worker published an invalid error protocol or event.")
    end
    message_owner(failure.owner, owner, "error message")
    if type(failure.code) ~= "string" or not worker_error_codes[failure.code] then
        raise("corrupt", "The artifact worker published an unknown error code.")
    end
    if type(failure.message) ~= "string" or #failure.message < 1 or #failure.message > 512 then
        raise("corrupt", "The artifact worker published an invalid error message.")
    end
    return failure.code, failure.message
end

analysis._validate_finished_message = validate_finished_message
analysis._validate_error_message = validate_error_message

local function await_finished(mcp, directory, owner, expected_bytes, channels, hard_deadline_at)
    local last_sequence, changed = nil, reaper.time_precise()
    local deadline = hard_deadline_at or (reaper.time_precise() + worker_safety_deadline_seconds)
    while reaper.time_precise() < deadline do
        local _, state = mcp.cancelled()
        if state then
            cancel_confirmed(mcp, directory, "The artifact analysis job was cancelled while computing.")
        end
        local finished = control(directory, "finished.json")
        if finished then
            return validate_finished_message(finished, owner, expected_bytes, channels)
        end
        local failure = control(directory, "error.json")
        if failure then
            local code, message = validate_error_message(failure, owner)
            raise(code, message)
        end
        if reaper.file_exists(directory .. separator .. "worker.exit") then
            raise("worker_lost", "The artifact worker exited without publishing a result.")
        end
        local progress = control(directory, "progress.json")
        if progress then
            local sequence = validate_progress_message(progress, owner, last_sequence)
            if sequence ~= last_sequence then
                last_sequence, changed = sequence, reaper.time_precise()
            end
        end
        if reaper.time_precise() - changed > worker_heartbeat_timeout then
            if not cancel_worker(mcp, directory) then
                raise("worker_lost", "The artifact worker heartbeat stopped and its exit is unconfirmed.")
            end
            raise("worker_lost", "The artifact worker heartbeat stopped for ten seconds.")
        end
        mcp.sleep(0.1, nil, "Analyzing captured audio")
    end
    if not cancel_worker(mcp, directory) then
        raise("worker_lost", "The artifact worker did not confirm its exit after the deadline.")
    end
    raise("deadline", "The artifact worker did not finish within its job deadline.")
end

local function stage_waveform(sink, directory, expected_bytes, mcp)
    local path = directory .. separator .. "waveform.part"
    local size = file_size(path)
    check(size == expected_bytes, "The artifact worker waveform file has the wrong size.")
    local file = io.open(path, "rb")
    check(file, "The artifact worker waveform file is unavailable.")
    local remaining = expected_bytes
    local ok, problem = pcall(function()
        while remaining > 0 do
            local count = math.min(1024 * 1024, remaining)
            local bytes = file:read(count)
            check(bytes and #bytes == count, "The artifact worker waveform ended early.")
            sink:append(bytes, 1024 * 1024)
            remaining = remaining - count
            if remaining > 0 then mcp.yield() end
        end
    end)
    file:close()
    if not ok then error(problem, 0) end
end

local function job_owner(mcp, project)
    local job = mcp.artifact_job
    check(job and job.record, "The analysis producer is not running in a managed job.")
    return {
        instance_id = context.instance_id, session_id = context.session_id,
        project_id = runtime.project_id(project), job_id = job.record.job_id,
    }
end

local function classify_worker_failure(started, confirmed, original)
    if started and not confirmed then
        return "worker_lost",
            "The started artifact worker exit was not confirmed; cleanup is pending."
    end
    return nil, original
end

analysis._classify_worker_failure = classify_worker_failure

local function run_worker(project, prepared, mode, mcp, deadline_at)
    if type(reaper.ExecProcess) ~= "function" or not has_worker_candidate() then
        raise("worker_unavailable", "No artifact worker manifest and verified launcher are available.")
    end
    local owner = job_owner(mcp, project)
    mcp.artifact_owner = owner
    local job_id = owner.job_id
    local hard_deadline_at = deadline_at
    if not hard_deadline_at then
        hard_deadline_at = reaper.time_precise()
            + (mode == "legacy_inline" and worker_safety_deadline_seconds or analysis_deadline_seconds)
    end
    local record = acquire_worker_slot(mcp, owner, mode, hard_deadline_at)
    local started = false
    local ok, result = pcall(function()
        local directory = store.worker_directory(job_id)
        if not windows then store.private_directory(store.artifact_workers_directory) end
        if not store.exclusive_directory(directory) then
            raise("worker_unavailable", "Could not exclusively create the private analysis worker directory.")
        end
        record.directory = directory
        local request = {
            protocol = 1, event = "capture", owner = owner, mode = mode,
            encoding = "interleaved_f64le", frames = prepared.frame_count,
            sample_rate_hz = prepared.sample_rate, channels = prepared.channels, bins = prepared.bins,
            source = {track_guid = prepared.track_guid, take_guid = prepared.take_guid,
                origin = prepared.origin},
            start_seconds = prepared.start_seconds, revision = prepared.revision,
        }
        if not store.publish_control(directory, "request.json", request) then
            raise("worker_unavailable", "Could not publish the private analysis request.")
        end
        check_wait(mcp, hard_deadline_at, "The analysis job expired before worker dispatch.")
        -- A failed/uncertain asynchronous host dispatch is never evidence
        -- that the supervisor did not run.
        register_worker_shutdown(mcp, directory, owner, function() return record.exit_confirmed end)
        local command, tag, stage
        if windows then
            local built, result = pcall(windows_supervisor_command, owner, function()
                mcp.yield()
                check_wait(mcp, hard_deadline_at, "The analysis job expired before worker dispatch.")
            end)
            if not built then
                if type(result) == "string" and result:match("^ARTIFACT%[") then error(result, 0) end
                raise("worker_unavailable", tostring(result))
            end
            command = result
        else
            -- The POSIX REAPER ExecProcess path reliably launches a short
            -- /bin/sh script but does not preserve a long argument vector on
            -- every host. Publish the fixed supervisor invocation beside the
            -- job and execute only the script path.
            local runner = directory .. separator .. "worker.sh"
            local system = host_os()
            check(system == "Linux" or system == "Darwin", "Unsupported worker host.")
            if system == "Linux" then
                local random = assert(io.open("/dev/urandom", "rb"))
                local bytes = random:read(16)
                check(random:close() and bytes and #bytes == 16, "Could not identify the private launch.")
                tag = bytes:gsub(".", function(c) return string.format("%02x", c:byte()) end)
                local base = store.directory .. "/pcm-" .. tag
                runner = base .. ".sh"
                stage = reserve_launch(mcp, base, "#!/bin/sh\nexec " .. supervisor_command("run", owner, tag), tag)
            else
                local script = "#!/bin/sh\nexec " .. supervisor_command("run", owner) .. "\n"
                if not store.publish_bytes(runner, script, #script, true) then
                    raise("worker_unavailable", "Could not publish the private analysis worker runner.")
                end
            end
            command = '/bin/sh "' .. runner .. '"'
        end
        started = true
        local launched
        if windows then launched = store.windows.launch(command)
        else launched = reaper.ExecProcess(command, -1) end
        check(launched ~= nil, "REAPER could not start the analysis worker supervisor.")
        local pcm = wait_ready(mcp, directory, owner, hard_deadline_at, tag, stage)
        mcp.analysis_worker_ready = true
        local audio_blocks = capture(project, mcp, directory, owner, prepared, mode, hard_deadline_at, pcm)
        local finished = await_finished(
            mcp, directory, owner, prepared.waveform_bytes, prepared.channels, hard_deadline_at)
        local completion_deadline = reaper.time_precise() + worker_completion_grace
        while not worker_exited(job_id, record) and reaper.time_precise() < completion_deadline do
            mcp.sleep(0.05)
        end
        check(record.exit_confirmed, "The artifact worker exit and free lock were not confirmed after completion.")
        return {finished = finished, audio_blocks = audio_blocks}
    end)
    if not started then
        release_worker_slot(record)
        if record.directory then
            record.unlaunched = true
            finish_worker(job_id, record)
        else
            active_worker_records[job_id] = nil
        end
    elseif not ok then
        if not worker_exited(job_id, record) then pcall(cancel_worker, mcp, record.directory) end
        finish_worker(job_id, record)
    end
    local lost_code, failure = classify_worker_failure(started, record.exit_confirmed, result)
    if lost_code then
        if type(mcp.artifact_cancel_unconfirmed) == "function" then
            pcall(mcp.artifact_cancel_unconfirmed, failure)
        end
        error("ARTIFACT[" .. lost_code .. "]:" .. failure, 0)
    end
    if not ok then error(failure, 0) end
    result.directory = record.directory
    result.worker = record
    return result
end

function analysis.export(project, prepared, sink, mcp)
    local result = run_worker(project, prepared, "artifact", mcp)
    local ok, descriptor = pcall(function()
        stage_waveform(sink, result.directory, prepared.waveform_bytes, mcp)
        sink.format.metrics = result.finished.metrics
        return sink:finish(result.finished.sha256, true)
    end)
    finish_worker(mcp.artifact_owner.job_id, result.worker)
    if not ok then error(descriptor, 0) end
    return descriptor
end

local function legacy_prepare(project, args)
    validate_rate_channels(args)
    local bins = args.bins or 128
    check(integer(bins, 1, 256), "bins must be an integer from 1 to 256.")
    local options_ok, create, object, kind = pcall(accessor_options, project, args)
    if not options_ok then
        raise("source_changed", "The analysis source is no longer available: " .. tostring(create))
    end
    local created_ok, accessor = pcall(create, object)
    if not created_ok or not accessor then
        raise("source_changed", "REAPER could not create the audio accessor for the current source.")
    end
    local bounds_ok, first, last = pcall(bounds, accessor)
    reaper.DestroyAudioAccessor(accessor)
    if not bounds_ok then
        raise("source_changed", "The audio accessor bounds changed during analysis.")
    end
    local start = args.start_seconds == nil and first or args.start_seconds
    check(common.finite(start) and start >= first and start <= last, "Invalid start_seconds.")
    local finish = args.end_seconds == nil and last or args.end_seconds
    check(common.finite(finish) and finish >= start and finish <= last, "Invalid end_seconds.")
    local frames = math.floor((finish - start) * args.sample_rate + 1e-8)
    check(frames >= 1 and frames * args.channels <= 8000000,
        "Analysis requires 1 to 8,000,000 interleaved samples.")
    bins = math.min(bins, frames)
    local waveform_bytes = 8 * bins * args.channels
    return {
        kind = kind, take_guid = args.take_guid, track_guid = args.track_guid,
        origin = args.take_guid and "take_accessor_seconds" or "project_seconds",
        start_seconds = start, frame_count = frames, sample_rate = args.sample_rate,
        channels = args.channels, bins = bins, revision = common.project_revision(project),
        first = first, last = last, waveform_bytes = waveform_bytes,
        capture_bytes = 8 * frames * args.channels, byte_count = waveform_bytes,
        reserved_bytes = 8 * frames * args.channels + waveform_bytes,
    }
end

local function reassemble_waveform(directory, prepared)
    local path = directory .. separator .. "waveform.part"
    local size = file_size(path)
    check(size == prepared.waveform_bytes, "The artifact worker waveform file has the wrong size.")
    local file = io.open(path, "rb")
    check(file, "The artifact worker waveform file is unavailable.")
    local bytes = file:read(size)
    file:close()
    check(bytes and #bytes == size, "The artifact worker waveform file could not be read.")
    local offsets = {}
    local width = 8 * prepared.bins
    for channel = 1, prepared.channels do
        local out = {}
        for bin = 1, prepared.bins do
            local offset = 1 + (channel - 1) * width + (bin - 1) * 8
            out[bin] = string.sub(bytes, offset, offset + 7)
        end
        offsets[channel] = table.concat(out)
    end
    return offsets
end

local function legacy_result(prepared, metrics, waveform, audio_blocks)
    return {
        kind = prepared.kind, revision = prepared.revision,
        start_seconds = prepared.start_seconds,
        end_seconds = prepared.start_seconds + prepared.frame_count / prepared.sample_rate,
        sample_rate = prepared.sample_rate, channels = prepared.channels,
        frames = prepared.frame_count, bins = prepared.bins, audio_blocks = audio_blocks,
        metrics = metrics, waveform_f32le = waveform, signal_stage = "pre_fx",
    }
end

-- A present-but-rejected companion is discovered in an already admitted job.
-- Reuse the guarded capture and return the legacy cooperative DSP result in
-- that same job, with the original interleaving, bin positions and f32 output.
local function legacy_cooperative_capture(project, prepared, mcp, deadline_at)
    local frames, channels, bins = prepared.frame_count, prepared.channels, prepared.bins
    local block_frames, read_block, close = open_capture(project, mcp, prepared, "legacy_inline")
    local metrics, ranges, waveform = {}, {}, {}
    for channel = 1, channels do
        metrics[channel] = {peak = 0, squares = 0, sum = 0, clipped_samples = 0}
        ranges[channel] = {}
        for bin = 1, bins do ranges[channel][bin] = {math.huge, -math.huge} end
    end
    local processed, audio_blocks = 0, 0
    while processed < frames do
        check_wait(mcp, deadline_at, "The analysis deadline elapsed during cooperative capture.")
        local count = math.min(block_frames, frames - processed)
        local samples, has_audio = read_block(processed, count)
        if has_audio then audio_blocks = audio_blocks + 1 end
        for offset = 0, count - 1 do
            local bin = math.floor((processed + offset) * bins / frames) + 1
            for channel = 1, channels do
                local sample = samples[offset * channels + channel]
                check(common.finite(sample), "Audio accessor returned a non-finite sample.")
                local metric, range = metrics[channel], ranges[channel][bin]
                local amplitude = math.abs(sample)
                metric.peak = math.max(metric.peak, amplitude)
                metric.squares = metric.squares + sample * sample
                metric.sum = metric.sum + sample
                if amplitude >= 1 then metric.clipped_samples = metric.clipped_samples + 1 end
                range[1], range[2] = math.min(range[1], sample), math.max(range[2], sample)
            end
        end
        processed = processed + count
        if processed < frames then mcp.progress(processed / frames, "Reading pre-FX audio") end
    end
    close()
    for channel, metric in ipairs(metrics) do
        metric.rms, metric.dc_offset = math.sqrt(metric.squares / frames), metric.sum / frames
        metric.squares, metric.sum = nil, nil
        local packed = {}
        for bin, range in ipairs(ranges[channel]) do
            packed[bin] = string.pack("<ff", range[1], range[2])
        end
        waveform[channel] = table.concat(packed)
    end
    return legacy_result(prepared, metrics, waveform, audio_blocks)
end

local function legacy_fallback(args, target)
    local handler = context.workflow_handler and context.workflow_handler("start_audio_analysis")
    check(type(handler) == "function", "The legacy audio analysis handler is unavailable.")
    local project = context.target_project(target)
    local forwarded = {}
    for key, value in pairs(args) do forwarded[key] = value end
    if forwarded.expected_revision ~= nil then
        forwarded.expected_revision = common.project_revision(project.pointer)
    end
    return handler(project.pointer, forwarded)
end

analysis._legacy_fallback = legacy_fallback

function analysis.start_legacy_job(args, target)
    validate_rate_channels(args)
    local bins = args.bins or 128
    check(integer(bins, 1, 256), "bins must be an integer from 1 to 256.")
    local deadline = args.deadline_seconds
    check(deadline == nil or (common.finite(deadline) and deadline > 0
        and deadline <= max_legacy_deadline_seconds),
        "deadline_seconds must be greater than zero and at most 3600.")
    if not has_worker_candidate() then
        -- Preserve the original large cooperative analysis path when the
        -- companion is absent, mismatched or unsupported on this host.
        return legacy_fallback(args, target)
    end
    local project = context.target_project(target)
    local revision = common.project_revision(project.pointer)
    local deadline_at = deadline and (reaper.time_precise() + deadline) or nil
    return runtime.start_native_job(project.pointer, {
        deadline_seconds = deadline, read_only = true, cooperative_cancel = true,
        expected_revision = revision,
    }, function(mcp)
        checked_revision(project.pointer, revision)
        local prepared = legacy_prepare(project.pointer, args)
        local available, result = pcall(run_worker, project.pointer, prepared, "legacy_inline", mcp, deadline_at)
        if not available then
            if not mcp.analysis_worker_ready and tostring(result):match("^ARTIFACT%[worker_unavailable%]") then
                check_wait(mcp, deadline_at, "The analysis deadline elapsed before cooperative fallback.")
                return legacy_cooperative_capture(project.pointer, prepared, mcp, deadline_at)
            end
            error(result, 0)
        end
        local ok, waveform = pcall(reassemble_waveform, result.directory, prepared)
        finish_worker(mcp.artifact_owner.job_id, result.worker)
        if not ok then error(waveform, 0) end
        local metrics = {}
        for channel, metric in ipairs(result.finished.metrics) do
            check(common.finite(metric.peak) and common.finite(metric.rms)
                and common.finite(metric.dc_offset) and integer(metric.clipped_samples, 0, max_frames),
                "The artifact worker returned invalid channel metrics.")
            metrics[channel] = {peak = metric.peak, rms = metric.rms, dc_offset = metric.dc_offset,
                clipped_samples = metric.clipped_samples}
        end
        return legacy_result(prepared, metrics, waveform, result.audio_blocks)
    end)
end

return analysis
