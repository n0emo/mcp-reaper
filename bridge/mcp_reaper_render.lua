local json, check, common, item, runtime = ...
local tools = {}
local windows = package.config:sub(1, 1) == "\\"
local separator = windows and "\\" or "/"
local artifact_ttl = 3600
local max_artifacts = 4096
local max_render_outputs = 1024
local max_render_target_bytes = 512 * 1024
-- The job wire has a separate 4096-node / 128 KiB string budget. Each
-- descriptor has at most 12 fields and less than 400 bytes of non-path text.
local max_managed_outputs = 128
local max_managed_path_bytes = 64 * 1024
local max_render_status_bytes = 1024 * 1024
local artifacts = rawget(common, "render_artifacts") or {}
common.render_artifacts = artifacts
local render_workers_directory = runtime.directory and (runtime.directory .. separator .. "render-workers-v1") or nil

local function render_owner_path(token)
    return render_workers_directory .. separator .. token .. ".json"
end

local function publish_render_owner(token, record)
    check(runtime.store and type(runtime.store.publish_private_record) == "function",
        "The private render owner journal is unavailable.")
    runtime.store.private_directory(render_workers_directory)
    check(runtime.store.publish_private_record(render_owner_path(token), record),
        "Could not publish the private render worker owner record.")
end

local settings = {
    settings_mask = {"RENDER_SETTINGS", 0, 2147483647},
    bounds_flag = {"RENDER_BOUNDSFLAG", 0, 7},
    channels = {"RENDER_CHANNELS", 1, 128},
    sample_rate = {"RENDER_SRATE", 0, 768000},
    start_seconds = {"RENDER_STARTPOS", -1000000000, 1000000000, "number"},
    end_seconds = {"RENDER_ENDPOS", -1000000000, 1000000000, "number"},
    tail_flags = {"RENDER_TAILFLAG", 0, 63},
    tail_ms = {"RENDER_TAILMS", 0, 86400000},
    dither_flags = {"RENDER_DITHER", 0, 31},
    normalize_flags = {"RENDER_NORMALIZE", 0, 2147483647},
    normalize_target = {"RENDER_NORMALIZE_TARGET", 0, 64, "number"},
    brickwall_limit = {"RENDER_BRICKWALL", 0, 64, "number"},
    directory = {"RENDER_FILE", 0, 4096, "string"},
    pattern = {"RENDER_PATTERN", 1, 1024, "string"},
    format = {"RENDER_FORMAT", 4, 8192, "string"},
    secondary_format = {"RENDER_FORMAT2", 0, 8192, "string"},
}

local function read_setting(project, setting)
    if setting[4] == "string" then
        local _, value = reaper.GetSetProjectInfo_String(project, setting[1], "", false)
        return common.utf8_string(value or "")
    end
    return reaper.GetSetProjectInfo(project, setting[1], 0, false)
end

local function write_setting(project, setting, value)
    if setting[4] == "string" then return reaper.GetSetProjectInfo_String(project, setting[1], value, true) end
    reaper.GetSetProjectInfo(project, setting[1], value, true)
    return true
end

local function targets(project, maximum, maximum_bytes, truncate)
    maximum = maximum or 64
    maximum_bytes = maximum_bytes or max_render_target_bytes
    local _, expanded = reaper.GetSetProjectInfo_String(project, "RENDER_TARGETS", "", false)
    local rows = json.array()
    local total, bytes = 0, 0
    for path in (expanded or ""):gmatch("[^;]+") do
        total = total + 1
        check(#path <= 4096, "Render target path exceeds the bridge's size limit.")
        if #rows < maximum and bytes + #path <= maximum_bytes then
            rows[#rows + 1] = common.utf8_string(path)
            bytes = bytes + #path
        elseif not truncate then
            check(false, "REAPER predicted more than " .. maximum
                .. " render outputs or an oversized render target list.")
        end
    end
    return rows, total, #rows < total
end

-- Lexically normalize an absolute path for containment checks. This does not
-- resolve symlinks; it only removes '.' and '..' components so predicted
-- targets cannot escape the configured render directory by spelling.
local function lexical_path(value)
    local source = windows and value:gsub("\\", "/") or value
    local prefix = ""
    if windows then
        local drive = source:match("^(%a:)/?")
        if drive then
            prefix = drive:upper()
            source = source:sub(#drive + 1)
        end
        if source:sub(1, 2) == "//" then
            prefix = "//"
            source = source:sub(3)
        end
    end
    local absolute = source:sub(1, 1) == "/"
    local components = {}
    for component in source:gmatch("[^/]+") do
        if component == "." then
        elseif component == ".." then
            if #components > 0 and components[#components] ~= ".." then
                components[#components] = nil
            elseif not absolute then
                components[#components + 1] = ".."
            end
        else
            components[#components + 1] = component
        end
    end
    local joined = table.concat(components, "/")
    if prefix ~= "" then
        if absolute then return prefix .. "/" .. joined end
        return prefix .. joined
    end
    if absolute then return "/" .. joined end
    return joined ~= "" and joined or "."
end

local function path_key(value)
    local key = lexical_path(value)
    if windows then key = key:lower() end
    return key
end

local function has_parent_component(value)
    local source = windows and value:gsub("\\", "/") or value
    for component in source:gmatch("[^/]+") do
        if component == "." or component == ".." then return true end
    end
    return false
end

local function relative_under(directory, target)
    local root, path = lexical_path(directory), lexical_path(target)
    local root_key, path_key_value = root, path
    if windows then
        root_key, path_key_value = root_key:lower(), path_key_value:lower()
    end
    if path_key_value == root_key then return nil end
    if root_key:sub(-1) ~= "/" then root_key = root_key .. "/" end
    if path_key_value:sub(1, #root_key) ~= root_key then return nil end
    return path:sub(#root_key + 1)
end

-- Settings can report a larger preview than the managed job result can hold.
local function render_state(project)
    local properties = {}
    for key, setting in pairs(settings) do properties[key] = read_setting(project, setting) end
    local rows, total, truncated = targets(project, max_render_outputs, max_render_target_bytes, true)
    return item.result(project, {settings = properties, targets = rows, target_count = total,
        targets_truncated = truncated})
end

function tools.get_render_settings(project, args)
    common.check_revision(project, args.expected_revision)
    return render_state(project)
end

local function validate_setting(key, value)
    local setting = settings[key]
    check(setting, "Unknown render setting " .. key .. ".")
    if setting[4] == "string" then
        item.text(value, setting[3], key, setting[2] == 0)
        check(#value >= setting[2] and not value:find("[\r\n;]"), "Invalid render " .. key .. ".")
        if key == "directory" and value ~= "" then
            item.absolute_path(value)
        elseif (key == "format" or key == "secondary_format") and value ~= "" then
            check(#value % 4 == 0 and value:match("^[%w+/]+=?=?$"), "Render format must be a four-byte sink ID or base64.")
        end
    elseif setting[4] == "number" then
        item.number(value, setting[2], setting[3], key)
    else
        check(common.integer(value, setting[2], setting[3]), "Invalid render setting " .. key .. ".")
    end
end

function tools.set_render_settings(project, args)
    common.check_revision(project, args.expected_revision, true)
    local new = args.settings
    check(json.is_object(new) and next(new), "Expected at least one render setting.")
    for key, value in pairs(new) do validate_setting(key, value) end
    local previous = {}
    for key, setting in pairs(settings) do previous[key] = read_setting(project, setting) end
    if (new.bounds_flag or previous.bounds_flag) == 0 then
        check((new.end_seconds or previous.end_seconds) > (new.start_seconds or previous.start_seconds),
            "Custom render bounds must have an end after their start.")
    end
    common.edit(project, "MCP: Set render settings", function()
        for key, value in pairs(new) do
            local setting = settings[key]
            check(write_setting(project, setting, value), "REAPER rejected render " .. key .. ".")
            local actual = read_setting(project, setting)
            if (key == "format" or key == "secondary_format") and #value == 4 then
                check(#actual >= 4, "REAPER did not retain the requested sink format.")
            else
                check(actual == value or (type(value) == "number" and math.abs(actual - value) <= 1e-8),
                    "REAPER did not retain render " .. key .. ".")
            end
        end
        reaper.MarkProjectDirty(project)
    end, function()
        for key in pairs(new) do
            check(write_setting(project, settings[key], previous[key])
                and read_setting(project, settings[key]) == previous[key], "Could not restore render " .. key .. ".")
        end
    end)
    return render_state(project)
end

local function write(path, content)
    local file = assert(io.open(path, "wb"))
    local ok, failure = file:write(content)
    local closed, close_failure = file:close()
    check(ok and closed, tostring(failure or close_failure or "Could not write render worker file."))
end

local function read(path, size)
    local file = io.open(path, "rb")
    if not file then return nil end
    local content = file:read(size)
    file:close()
    return content
end

local function file_size(path)
    local file = io.open(path, "rb")
    if not file then return nil end
    local bytes = file:seek("end")
    file:close()
    return bytes
end

-- Recover an exact decoded sample-frame count without rounding seconds. This only
-- accepts formats whose container states the frame count unambiguously.
local function wave_frame_count(path, expected_rate, expected_channels)
    local file = io.open(path, "rb")
    if not file then return nil, "The rendered output cannot be opened." end
    local function take(offset, count)
        if not file:seek("set", offset) then return nil end
        return file:read(count)
    end
    local function u16(bytes, offset)
        if #bytes < offset + 2 then return nil end
        return string.unpack("<I2", bytes, offset + 1)
    end
    local function u32(bytes, offset)
        if #bytes < offset + 4 then return nil end
        return string.unpack("<I4", bytes, offset + 1)
    end
    local result, failure
    local header = take(0, 12)
    if header and (#header == 12) and (header:sub(1, 4) == "RIFF" or header:sub(1, 4) == "RF64") then
        local riff_size = u32(header, 4)
        local offset, fmt, fact, data_size, saw_ds64 = 12, nil, nil, nil, header:sub(1, 4) ~= "RF64"
        if header:sub(1, 4) == "RF64" and not (riff_size == 0xffffffff) then saw_ds64 = true end
        for _ = 1, 1024 do
            local chunk = take(offset, 8)
            if not chunk or #chunk < 8 then break end
            local id, size = chunk:sub(1, 4), u32(chunk, 4)
            local body = offset + 8
            if id == "ds64" and not saw_ds64 then
                local value = take(body, 16)
                local rebuilt = value and u32(value, 8)
                if rebuilt then data_size, saw_ds64 = rebuilt, true end
            elseif id == "fmt " and size and size >= 16 and size <= 4096 then
                local value = take(body, size)
                local format, channels, rate, block = value and u16(value, 0), value and u16(value, 2),
                    value and u32(value, 4), value and u16(value, 12)
                if format == 0xfffe and value and size >= 40 then format = u16(value, 24) end
                if format and channels and rate and block then
                    fmt = {format = format, channels = channels, rate = rate, block = block}
                end
            elseif id == "fact" and size and size >= 4 and size <= 4096 then
                local value = take(body, 4)
                fact = value and u32(value, 0)
            elseif id == "data" and size then
                if header:sub(1, 4) == "RF64" and size == 0xffffffff then
                    if not data_size then break end
                else
                    data_size = size
                end
                break
            end
            if not size then break end
            offset = body + size + (size % 2)
            if offset > 16 * 1024 * 1024 then break end
        end
        if fmt and data_size then
            local frames = fact
            if not frames then
                if fmt.block and fmt.block > 0 and data_size % fmt.block == 0 then
                    frames = math.floor(data_size / fmt.block)
                end
            end
            if frames and common.integer(frames, 0, 9007199254740991)
                and fmt.channels == expected_channels and fmt.rate == expected_rate then
                result = frames
            else
                failure = "The rendered WAVE frame count is unavailable."
            end
        else
            failure = "The rendered output is not a readable WAVE container."
        end
    else
        failure = "Only WAVE render outputs provide an exact decoded frame count."
    end
    file:close()
    return result, failure
end

local function install_dir()
    local base = reaper.GetExePath()
    local candidates = windows and {base .. "\\reaper.exe"}
        or {base .. "/reaper", base .. "/REAPER", base .. "/Contents/MacOS/REAPER",
            base .. "/REAPER.app/Contents/MacOS/REAPER"}
    for _, candidate in ipairs(candidates) do
        if reaper.file_exists(candidate) then return candidate end
    end
    error("Could not locate the native REAPER executable for the render worker.", 0)
end

local function project_dir(project)
    local index = 0
    while true do
        local candidate, path = reaper.EnumProjects(index, "")
        if not candidate then break end
        if candidate == project then
            local parent, name
            if path then parent, name = path:match("^(.*[/\\])([^/\\]+)$") end
            check(parent, "Save the project in a local directory before starting a managed render.")
            return parent, (name:gsub("%.[Rr][Pp][Pp]$", ""))
        end
        index = index + 1
    end
    error("The originating project tab has closed.", 0)
end

local function shell_quote(value)
    return "'" .. value:gsub("'", "'\\''") .. "'"
end

local function powershell_quote(value)
    return "'" .. value:gsub("'", "''") .. "'"
end

local function worker_binding(owner)
    local lines = {"version=2"}
    for _, key in ipairs({"token", "instance_id", "session_id", "project_id", "job_id"}) do
        local value = owner[key]
        check(type(value) == "string" and #value <= 128 and value:match("^[%w_{}%-]+$"),
            "Invalid managed render worker identity.")
        lines[#lines + 1] = key .. "=" .. value
    end
    return table.concat(lines, "\n") .. "\n"
end

local function decode_settlement(body, binding, count)
    if not body or body:sub(1, #binding) ~= binding then return nil end
    local code, remaining = body:sub(#binding + 1):match("^exit_code=(%-?%d+)\n(.*)$")
    local exit_code = tonumber(code)
    if not exit_code or not common.integer(exit_code, -2147483648, 2147483647)
        or tostring(exit_code) ~= code then return nil end
    if count then
        local encoded, lines = remaining:match("^files=(%d+)\n(.*)$")
        if not encoded or tonumber(encoded) ~= count then return nil end
        local digests = {}
        for index = 1, count do
            local digest, tail = lines:match("^sha256=([0-9a-f]*)\n(.*)$")
            if digest == nil then return nil end
            if (exit_code == 0 and #digest ~= 64) or (exit_code ~= 0 and digest ~= "") then return nil end
            digests[index] = digest
            lines = tail
        end
        if lines ~= "" then return nil end
        return exit_code, digests
    end
    local digest = remaining:match("^sha256=([0-9a-f]*)\n$")
    if digest == nil then return nil end
    if (exit_code == 0 and #digest ~= 64) or (exit_code ~= 0 and digest ~= "") then return nil end
    return exit_code, {digest}
end

local function worker_script(executable, ini, resources, profile, snapshot, staged, target, status, cancel, log,
        lock, deadline, owner, manifest)
    local args = {executable, ini, resources, profile, snapshot, staged, target, status, cancel, log, lock,
        tostring(deadline), worker_binding(owner), manifest or ""}
    if windows then
        for index, value in ipairs(args) do args[index] = powershell_quote(value) end
        return "\239\187\191" .. "$exe,$ini,$resources,$profile,$snapshot,$stage,$target,$statusFile,$cancel,$log,$lock,$deadline,$binding,$manifest = "
            .. table.concat(args, ",") .. [[

if ($args.Count -ne 0) { exit 1 }
$ErrorActionPreference = 'Stop'
$binding = $binding.Replace("`r`n", "`n")
function Get-RenderDigest([string]$path) {
    # REAPER can inherit a restricted PSModulePath without Get-FileHash.
    $stream = [IO.File]::OpenRead($path)
    try {
        $sha = [Security.Cryptography.SHA256]::Create()
        try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '').ToLowerInvariant() }
        finally { $sha.Dispose() }
    } finally { $stream.Dispose() }
}
function Publish-Record($path, $body) {
    $stream = [IO.File]::Open(($path + ".tmp"), [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
    try {
        $bytes = [Text.Encoding]::ASCII.GetBytes($binding + $body)
        $stream.Write($bytes, 0, $bytes.Length)
    } finally { $stream.Dispose() }
    # This two-argument overload is available in Windows PowerShell 5.1.
    # The temporary and destination are siblings, and an existing destination wins.
    [IO.File]::Move(($path + ".tmp"), $path)
}
function Remove-Profile($directory) {
    foreach ($entry in Get-ChildItem -LiteralPath $directory -Force) {
        if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            if ($entry.PSIsContainer) { [IO.Directory]::Delete($entry.FullName) }
            else { [IO.File]::Delete($entry.FullName) }
        } elseif ($entry.PSIsContainer) { Remove-Profile $entry.FullName }
        else { [IO.File]::Delete($entry.FullName) }
    }
    [IO.Directory]::Delete($directory)
}
$code = 1
$digest = ""
$digests = @()
$fileCount = 0
$process = $null
$launchAttempted = $false
$exited = $false
$lockPublished = $false
$profileCreated = $false
try {
    if ($manifest) {
        $lines = @([IO.File]::ReadAllLines($manifest, [Text.Encoding]::UTF8))
        $fileCount = $lines.Count
    }
    if (Test-Path -LiteralPath $cancel) { throw "Render cancelled." }
    if (Test-Path -LiteralPath $profile) { throw "Render profile already exists." }
    New-Item -ItemType Directory -Path $profile | Out-Null
    $profileCreated = $true
    $workerIni = Join-Path $profile "reaper.ini"
    Copy-Item -LiteralPath $ini -Destination $workerIni -ErrorAction Stop
    Get-ChildItem -LiteralPath $resources -File |
        Where-Object { $_.Name -match '^reaper-(vstplugins|clap|fxoptions|install-rev|jsfx|license\.rk|reginfo2\.ini)' } |
        Copy-Item -Destination $profile
    foreach ($name in 'Effects','Presets','Data','UserPlugins') {
        $source = Join-Path $resources $name
        if (Test-Path -LiteralPath $source -PathType Container) {
            $destination = Join-Path $profile $name
            New-Item -ItemType Junction -Path $destination -Target $source -ErrorAction Stop | Out-Null
        }
    }
    $env:MCP_REAPER_BRIDGE_DIR = Join-Path $profile 'bridge'
    $arguments = '-newinst -nosplash -ignoreerrors -cfgfile "' + $workerIni + '" -renderproject "' + $snapshot + '"'
    $launchAttempted = $true
    $process = Start-Process -FilePath $exe -ArgumentList $arguments -PassThru -RedirectStandardOutput $log -RedirectStandardError ($log + ".err")
    # Keep the handle to this exact child across failures and PID reuse.
    $null = $process.Handle
    $started = $process.StartTime.ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ", [Globalization.CultureInfo]::InvariantCulture)
    Publish-Record $lock "pid=$($process.Id)`nstart=$started`nkind=windows-start`n"
    $lockPublished = $true
    while (-not $process.WaitForExit(100)) {
        if ((Test-Path -LiteralPath $cancel) -or ([DateTimeOffset]::UtcNow).ToUnixTimeSeconds() -ge ([long]$deadline)) {
            throw "Render cancelled."
        }
    }
    $exited = $true
    $code = $process.ExitCode
    if (Test-Path -LiteralPath $cancel) { $code = 1 }
    if ($manifest) {
        if ($code -eq 0) {
            foreach ($relative in $lines) {
                $stagedFile = Join-Path $stage $relative
                if (-not (Test-Path -LiteralPath $stagedFile -PathType Leaf)) { $code = 1; break }
                $digests += Get-RenderDigest $stagedFile
            }
        }
        if ($code -ne 0) { $digests = @() }
    } elseif ($code -eq 0) {
        $digest = Get-RenderDigest $stage
    }
} catch {
    $failure = $_
    $code = 1
    $digest = ""
    $digests = @()
    if ($null -ne $process -and -not $exited) {
        try { if (-not $process.HasExited) { $process.Kill() } } catch {}
        try { $exited = $process.WaitForExit(3000) } catch {}
    }
    try { [IO.File]::AppendAllText($log + ".err", $failure.ToString() + "`n", [Text.Encoding]::UTF8) } catch {}
}
if ($launchAttempted -and (-not $exited -or -not $lockPublished)) { exit 1 }
if ($profileCreated) {
    try {
        $entry = Get-Item -LiteralPath $profile -Force
        if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Render profile identity changed." }
        Remove-Profile $profile
    } catch { exit 1 }
}
# A child can exit before the next polling iteration or while cancellation is
# being requested. Honor the marker even if the child already exited cleanly.
if (Test-Path -LiteralPath $cancel) { $code = 1; $digest = "" }
if ($manifest) {
    $body = "exit_code=$code`nfiles=$fileCount`n"
    if ($code -eq 0) {
        foreach ($hash in $digests) { $body += "sha256=$hash`n" }
    } else {
        for ($index = 0; $index -lt $fileCount; $index++) { $body += "sha256=`n" }
    }
    Publish-Record $statusFile $body
} else {
    Publish-Record $statusFile "exit_code=$code`nsha256=$digest`n"
}
]]
    end
    local names = {"exe", "ini", "resources", "profile", "snapshot", "stage", "target", "status_file",
        "cancel", "log", "lock", "deadline", "binding", "manifest"}
    for index, value in ipairs(args) do args[index] = names[index] .. "=" .. shell_quote(value) end
    return table.concat(args, "\n") .. [[

[ "$#" -eq 0 ] || exit 1
code=1
digest=
file_count=0
digest_file="$stage/.mcp-render-digests"
umask 077
if [ -n "$manifest" ]; then
    file_count=$(wc -l <"$manifest" | tr -d ' \t\r\n')
fi
publish_record() {
    path=$1
    shift
    (set -C; { printf '%s' "$binding" && printf '%s\n' "$@"; } >"$path.tmp") &&
        link "$path.tmp" "$path"
}
publish_body() {
    path=$1
    body=$2
    (set -C; { printf '%s' "$binding" && cat "$body"; } >"$path.tmp") &&
        link "$path.tmp" "$path"
}
profile_created=no
# Verify process identity is available before starting a child. In particular,
# macOS may refuse to run its privileged ps inside a restricted application.
if ! LC_ALL=C TZ=UTC /bin/ps -p "$$" -o lstart= >/dev/null 2>&1; then
    printf '%s\n' 'Cannot verify render process identity with /bin/ps.' >"$log"
elif [ ! -e "$cancel" ] && mkdir "$profile"; then
    profile_created=yes
fi
if [ "$profile_created" = yes ] && cp -- "$ini" "$profile/reaper.ini"; then
    for cache in "$resources"/reaper-vstplugins*.ini "$resources"/reaper-clap*.ini \
            "$resources"/reaper-auplugins*-bc.ini \
            "$resources"/reaper-fxoptions.ini "$resources"/reaper-install-rev.txt \
            "$resources"/reaper-license.rk "$resources"/reaper-reginfo2.ini; do
        if [ -f "$cache" ]; then cp -- "$cache" "$profile/"; fi
    done
    for name in Effects Presets presets Data UserPlugins; do
        # APFS may resolve Presets and presets to the same entry. Never
        # follow a link already created here and write inside the source.
        if [ -d "$resources/$name" ] && [ ! -L "$profile/$name" ]; then
            ln -s "$resources/$name" "$profile/$name"
        fi
    done
    export MCP_REAPER_BRIDGE_DIR="$profile/bridge"
    grouped=no
    if command -v setsid >/dev/null 2>&1; then
        setsid "$exe" -newinst -nosplash -ignoreerrors -cfgfile "$profile/reaper.ini" -renderproject "$snapshot" >"$log" 2>&1 &
        grouped=yes
    else
        "$exe" -newinst -nosplash -ignoreerrors -cfgfile "$profile/reaper.ini" -renderproject "$snapshot" >"$log" 2>&1 &
    fi
    pid=$!
    started=$(LC_ALL=C TZ=UTC /bin/ps -p "$pid" -o lstart= 2>/dev/null)
    lock_published=no
    if [ -n "$started" ] && publish_record "$lock" "pid=$pid" "start=$started" "kind=posix-ps-start"; then
        lock_published=yes
    fi
    while kill -0 "$pid" 2>/dev/null; do
        if [ "$lock_published" = no ] || [ -f "$cancel" ] || [ "$(date +%s)" -ge "$deadline" ]; then
            # Signal only the direct child with the observed start identity.
            current=$(LC_ALL=C TZ=UTC /bin/ps -p "$pid" -o lstart= 2>/dev/null)
            if [ -z "$started" ] || [ "$current" != "$started" ]; then
                if kill -0 "$pid" 2>/dev/null; then exit 1; fi
                break
            fi
            group=$(LC_ALL=C /bin/ps -p "$pid" -o pgid= 2>/dev/null | tr -d ' ')
            signal_pid=$pid
            if [ "$grouped" = yes ] && [ "$group" = "$pid" ]; then signal_pid=-$pid; fi
            kill -TERM -- "$signal_pid" 2>/dev/null || kill -TERM "$signal_pid" 2>/dev/null
            sleep 0.25
            current=$(LC_ALL=C TZ=UTC /bin/ps -p "$pid" -o lstart= 2>/dev/null)
            if [ "$current" = "$started" ]; then
                kill -KILL -- "$signal_pid" 2>/dev/null || kill -KILL "$signal_pid" 2>/dev/null
            fi
            attempts=0
            while kill -0 "$pid" 2>/dev/null; do
                [ "$attempts" -lt 30 ] || exit 1
                attempts=$((attempts + 1))
                sleep 0.1
            done
            break
        fi
        sleep 0.1
    done
    wait "$pid"
    code=$?
    # An unrecognized wait target is not an exit confirmation.
    [ "$code" -ne 127 ] || exit 1
    [ "$lock_published" = yes ] || exit 1
    if [ -e "$cancel" ]; then code=1; fi
    if [ -n "$manifest" ]; then
        if [ "$code" -eq 0 ]; then
            : >"$digest_file"
            index=0
            while IFS= read -r relative || [ -n "$relative" ]; do
                index=$((index + 1))
                staged_file=$stage/$relative
                if [ ! -f "$staged_file" ]; then code=1; break; fi
                if command -v sha256sum >/dev/null 2>&1; then
                    hash=$(sha256sum <"$staged_file")
                elif [ -x /usr/bin/openssl ]; then
                    hash=$(/usr/bin/openssl dgst -sha256 -r <"$staged_file")
                else
                    code=1
                    break
                fi
                hash=${hash%% *}
                if [ "${#hash}" -ne 64 ]; then code=1; break; fi
                printf 'sha256=%s\n' "$hash" >>"$digest_file" || { code=1; break; }
            done <"$manifest"
            if [ "$code" -eq 0 ] && [ "$index" -ne "$file_count" ]; then code=1; fi
        fi
    elif [ "$code" -eq 0 ] && [ -f "$stage" ]; then
        if command -v sha256sum >/dev/null 2>&1; then
            digest=$(sha256sum <"$stage")
        elif [ -x /usr/bin/openssl ]; then
            digest=$(/usr/bin/openssl dgst -sha256 -r <"$stage")
        fi
    fi
fi
if [ "$profile_created" = yes ]; then rm -rf -- "$profile" || exit 1; fi
if [ -e "$cancel" ]; then code=1; digest=; fi
if [ -n "$manifest" ]; then
    body=$digest_file.body
    {
        printf 'exit_code=%s\n' "$code"
        printf 'files=%s\n' "$file_count"
        if [ "$code" -eq 0 ] && [ -f "$digest_file" ]; then
            cat "$digest_file"
        else
            index=0
            while [ "$index" -lt "$file_count" ]; do printf 'sha256=\n'; index=$((index + 1)); done
        fi
    } >"$body" || exit 1
    # The launcher leaves the lock in place and publishes the proof as its last write.
    publish_body "$status_file" "$body" || exit 1
    rm -f -- "$body"
else
    digest=${digest%% *}
    if [ "$code" -eq 0 ] && [ "${#digest}" -ne 64 ]; then code=1; digest=; fi
    # The launcher leaves the lock in place and publishes the proof as its last write.
    publish_record "$status_file" "exit_code=$code" "sha256=$digest"
fi
]]
end

local function stage_snapshot(snapshot, staged_output, stage_dir, project_name)
    local input = assert(io.open(snapshot, "rb"))
    local temporary = snapshot .. ".stage"
    local output, failure = io.open(temporary, "wb")
    if not output then input:close(); error(failure, 0) end
    local ok, problem = pcall(function()
        local header = input:read(1024 * 1024)
        check(header, "The render snapshot is empty.")
        local count
        header, count = header:gsub('(\n  RENDER_FILE )[^\r\n]+', function(prefix)
            return prefix .. '"' .. staged_output .. '"'
        end, 1)
        check(count == 1, "The saved snapshot does not contain its native render path.")
        -- The snapshot lives next to the original so relative media remains
        -- usable. Preserve the original basename when REAPER expands $project.
        header = header:gsub('(\n  RENDER_PATTERN )([^\r\n]+)', function(prefix, pattern)
            local expanded = pattern:gsub("%$([%w_]+)", function(name)
                if name:lower() ~= "project" then return "$" .. name end
                check(not project_name:find('[%z\1-\31\127$/\\;"]'),
                    "The original project name cannot be safely expanded in this render pattern.")
                return project_name
            end)
            if expanded ~= pattern and expanded:find("%s") and not expanded:match('^["\'`]') then
                expanded = '"' .. expanded .. '"'
            end
            return prefix .. expanded
        end, 1)
        header = header:gsub('(\n  RENDER_EXTRAFILEDIR )[^\r\n]+', function(prefix)
            return prefix .. '"' .. stage_dir .. '"'
        end, 1)
        check(output:write(header), "Could not write the staged render snapshot.")
        while true do
            local block = input:read(1024 * 1024)
            if not block then break end
            check(output:write(block), "Could not write the staged render snapshot.")
        end
    end)
    input:close()
    local closed = output:close()
    if not ok then error(problem, 0) end
    check(closed, "Could not finish the staged render snapshot.")
    if windows then check(os.remove(snapshot), "Could not replace the original render snapshot.") end
    check(os.rename(temporary, snapshot), "Could not install the staged render snapshot.")
end

local function render_text(value, maximum, label)
    if type(item.text) == "function" then return item.text(value, maximum, label) end
    check(type(value) == "string" and #value > 0 and #value <= maximum
        and not value:find("\0", 1, true) and utf8.len(value), "Invalid " .. label .. ".")
    return value
end

local function render_plan(project, maximum, maximum_bytes)
    local directory = read_setting(project, settings.directory)
    item.absolute_path(directory)
    render_text(directory, 4096, "render directory")
    check(not has_parent_component(directory) and not directory:find("[%z\1-\31\127]") and not directory:find('[;"]'),
        "Render directory cannot contain control characters, quotes or semicolons.")
    local pattern = read_setting(project, settings.pattern)
    render_text(pattern, 1024, "render pattern")
    local portable_pattern = pattern:gsub("\\", "/")
    check(not portable_pattern:match("^[/~]") and not portable_pattern:match("^%a:")
        and not portable_pattern:find("[%z\1-\31\127;]") and not portable_pattern:find("/+$")
        and not portable_pattern:match("^%.%.?/?$") and not ("/" .. portable_pattern .. "/"):find("/%.%.?/"),
        "Managed rendering requires a relative render pattern without parent components or control characters.")
    local rows = targets(project, maximum or max_managed_outputs, maximum_bytes or max_managed_path_bytes, false)
    check(#rows > 0, "REAPER predicted no render outputs for the current render settings.")
    local plan = {directory = directory, directory_key = path_key(directory), pattern = pattern, rows = rows}
    local seen = {}
    for index = 1, #rows do
        local target = rows[index]
        item.absolute_path(target)
        check(#target <= 4096 and not target:find("[%z\1-\31\127]"), "Unsupported render target path.")
        check(not has_parent_component(target), "Render target contains a parent path component.")
        local relative = relative_under(directory, target)
        check(relative and relative ~= "", "Render target is outside the configured render directory.")
        local key = path_key(target)
        check(not seen[key], "REAPER predicted duplicate render target paths.")
        seen[key] = true
        plan[index] = {target = target, relative = relative, key = key}
    end
    return plan
end

local function same_plan(first, second)
    if #first ~= #second or first.directory_key ~= second.directory_key
        or first.pattern ~= second.pattern then return false end
    for index = 1, #first do
        if first[index].key ~= second[index].key or first[index].target ~= second[index].target then
            return false
        end
    end
    return true
end

local function prune_artifacts()
    local now, count = os.time(), 0
    for id, record in pairs(artifacts) do
        if record.expires_unix <= now then
            artifacts[id] = nil
        else
            count = count + 1
        end
    end
    if count < max_artifacts then return end
    local oldest
    for id, record in pairs(artifacts) do
        if not oldest or record.expires_unix < artifacts[oldest].expires_unix then oldest = id end
    end
    artifacts[oldest] = nil
end

local function verify_output(path, digest)
    local bytes = file_size(path)
    check(bytes and bytes > 0, "REAPER did not create a nonempty file at the staged output path.")
    local source = reaper.PCM_Source_CreateFromFileEx(path, true)
    check(source, "REAPER could not decode the rendered output as audio.")
    local ok, metadata = pcall(function()
        local length, in_qn = reaper.GetMediaSourceLength(source)
        local rate = reaper.GetMediaSourceSampleRate(source)
        local channels = reaper.GetMediaSourceNumChannels(source)
        check(not in_qn and common.finite(length) and length > 0 and rate > 0 and channels > 0,
            "The rendered output does not contain readable sampled audio.")
        local format = common.utf8_string(reaper.GetMediaSourceType(source, "") or "")
        check(#format <= 64, "The rendered audio format name exceeds the descriptor limit.")
        return {format = format, length_seconds = length,
            sample_rate = rate, channels = channels}
    end)
    reaper.PCM_Source_Destroy(source)
    if not ok then error(metadata, 0) end
    metadata.bytes = bytes
    check(digest and #digest == 64, "The render worker could not compute a SHA-256 digest.")
    metadata.sha256 = digest:lower()
    local frames, failure = wave_frame_count(path, metadata.sample_rate, metadata.channels)
    metadata.frame_count, metadata.frame_count_unavailable = frames, failure
    return metadata
end

local function register_artifact(project, metadata)
    local id = metadata.artifact_id
    prune_artifacts()
    artifacts[id] = {artifact_id = id, project_id = runtime.project_id(project), path = metadata.path,
        bytes = metadata.bytes, sha256 = metadata.sha256, format = metadata.format,
        sample_rate = metadata.sample_rate, channels = metadata.channels,
        frame_count = metadata.frame_count, length_seconds = metadata.length_seconds,
        expires_unix = metadata.expires_unix}
    return metadata
end

local function prepare_artifact(path, metadata)
    metadata.artifact_id, metadata.path = common.guid(reaper.genGuid()), path
    metadata.expires_unix = os.time() + artifact_ttl
    return metadata
end

-- Internal producer seam for offline tests and artifact export. The bridge
-- dispatches only named entries from the returned tools table.
common.render_add_artifact = function(project, path, metadata)
    return register_artifact(project, prepare_artifact(path, metadata))
end
common.render_worker_script = worker_script
common.render_plan = render_plan
common.render_find_artifact = function(project, id)
    local artifact = artifacts[id]
    local project_id = runtime.project_id(project)
    if artifact then
        if artifact.project_id == project_id and artifact.expires_unix > os.time() then return artifact end
        return
    end
    -- The publisher may have committed the canonical journal before Lua
    -- observed its final notification. Recover descriptors on demand.
    if not runtime.store or not runtime.store.jobs then return end
    for _, job in ipairs(runtime.store.jobs(true, 64, project_id)) do
        if job.state == "completed" and job.session_id == runtime.session_id and type(job.render_files) == "table" then
            for _, row in ipairs(job.render_files) do
                if row.artifact_id == id and row.expires_unix > os.time() then
                    register_artifact(project, row)
                    return artifacts[id]
                end
            end
        end
    end
end

function tools.start_render(project, args)
    common.check_revision(project, args.expected_revision, true)
    local plan = render_plan(project)
    local executable = install_dir()
    local parent, project_name = project_dir(project)
    local ini, resources = reaper.get_ini_file(), reaper.GetResourcePath()
    check(ini and reaper.file_exists(ini), "Could not locate the current native REAPER configuration.")
    local duration = args.deadline_seconds or 600
    return runtime.start_native_job(project, {deadline_seconds = duration, read_only = true,
        -- The trusted producer can encode a full bounded descriptor list and
        -- its durable journal in one turn. User Lua jobs retain their budget.
        cooperative_cancel = true, instruction_limit = 4000000}, function(mcp)
        common.check_revision(project, args.expected_revision, true)
        local current = render_plan(project)
        check(same_plan(plan, current), "The predicted render targets changed before starting.")
        local multi = #plan > 1
        local token = "mcp-render-" .. reaper.genGuid():gsub("[{}%-]", ""):lower()
        local snapshot = parent .. "." .. token .. ".rpp"
        local base = runtime.directory .. separator .. token
        local launcher_ext = windows and ".ps1" or ".sh"
        local launcher, status, cancel, log = base .. launcher_ext, base .. ".done", base .. ".cancel", base .. ".log"
        local lock = base .. ".lock"
        local profile = base .. ".profile"
        local transaction = base .. ".transaction"
        local stage_dir = transaction .. separator .. "audio"
        local manifest = transaction .. separator .. "targets"
        local publisher = transaction .. separator .. "publisher.ps1"
        local publisher_launcher = transaction .. separator .. "publisher.sh"
        check(not launcher:find('["\r\n]') and not transaction:find('["\r\n]'),
            "Bridge directory contains a character unsupported by the render launcher.")
        for _, row in ipairs(plan) do
            row.staged = stage_dir .. separator .. (windows and row.relative:gsub("/", "\\") or row.relative)
        end
        local native_job = mcp.artifact_job
        local job = native_job and native_job.record
        local project_id = runtime.project_id(project)
        check(job and job.job_id and job.instance_id == runtime.instance_id
            and job.session_id == runtime.session_id and job.project_id == project_id,
            "The render worker requires an active job in its own project and session.")
        local owner = {
            version = 2, token = token, instance_id = runtime.instance_id,
            session_id = runtime.session_id, project_id = project_id,
            job_id = job.job_id, created_unix_ms = os.time() * 1000,
            state = "prepared",
            known_files = json.array({token .. launcher_ext, token .. ".done",
                token .. ".done.tmp", token .. ".cancel", token .. ".cancel.abandon", token .. ".log",
                token .. ".log.err", token .. ".lock", token .. ".lock.tmp", token .. ".profile"}),
        }
        local binding = worker_binding(owner)
        local function tx_path(name)
            return transaction .. separator .. name
        end
        local function publication_status()
            local body = read(tx_path("status"), 4096)
            if body and body:sub(1, #binding) == binding then
                return body:sub(#binding + 1):match("^(%a+)\n(.*)$")
            end
        end
        local function stop_publication()
            write(tx_path("cancel"), "")
            local until_time = reaper.time_precise() + 6
            repeat
                local state = publication_status()
                if state and state ~= "ready" then return end
                mcp.sleep(0.025)
            until reaper.time_precise() >= until_time
        end
        local function read_settlement()
            return decode_settlement(read(status, max_render_status_bytes), binding, multi and #plan or nil)
        end
        local function mark_owner(state, extra)
            owner.state, owner.updated_unix_ms = state, os.time() * 1000
            for key, value in pairs(extra or {}) do owner[key] = value end
            publish_render_owner(token, owner)
        end
        local function owner_exists()
            local known = {launcher, status, status .. ".tmp", cancel, cancel .. ".abandon", log, log .. ".err",
                lock, lock .. ".tmp", profile}
            for _, path in ipairs(known) do
                if reaper.file_exists(path) then return true end
            end
            return false
        end
        mark_owner("prepared")
        local launch_attempted, publisher_attempted, renderer_settled = false, false, false
        local function settle()
            mark_owner("settled", {worker_stopped = true, status_seen = true,
                worker_exit_unix_ms = os.time() * 1000})
            renderer_settled = true
            write(tx_path("release"), "")
        end
        local transaction_created, snapshot_created = false, false
        mcp.finally(function()
            if publisher_attempted then write(tx_path("cancel"), "") end
            if launch_attempted then
                if not read_settlement() then
                    write(cancel, "cancel")
                    return
                end
                if owner.state ~= "settled" then settle() end
            end
            if snapshot_created then
                os.remove(snapshot)
                os.remove(snapshot .. ".stage")
            end
            for _, path in ipairs({launcher, status, status .. ".tmp", cancel,
                cancel .. ".abandon", log, log .. ".err", lock, lock .. ".tmp"}) do os.remove(path) end
            local state = publication_status()
            if transaction_created and (not publisher_attempted or state == "committed" or state == "failed")
                and (not launch_attempted or renderer_settled) then
                for _, name in ipairs({"request.json", "status", "cancel", "renderer", "release", "go",
                    "targets", "candidate.json", "publisher.exec", "publisher.sh", "publisher.ps1", "publisher.log"}) do
                    os.remove(tx_path(name))
                end
                if windows then
                    runtime.store.windows.run("[IO.Directory]::Delete(" .. runtime.store.windows.literal(transaction) .. ")")
                else
                    os.remove(transaction)
                end
            end
            if not owner_exists() then os.remove(render_owner_path(token)) end
        end)
        check(runtime.store.exclusive_directory(transaction, owner), "Could not create the private render transaction directory.")
        transaction_created = true
        local relative = json.array()
        for index, row in ipairs(plan) do relative[index] = row.relative end
        local deadline = os.time() + math.ceil(duration) + 2
        check(runtime.store.publish_private_record(tx_path("request.json"), {
            directory = lexical_path(plan.directory), relative = relative, token = token, binding = binding,
            deadline = deadline, journal = runtime.store.job_path(job.instance_id, job.job_id),
        }), "Could not prepare the private render transaction.")
        local module_dir = debug.getinfo(1, "S").source:match("^@(.*[/\\])")
        local publisher_command
        if windows then
            write(publisher, "\239\187\191" .. assert(loadfile(module_dir .. "mcp_reaper_render_publisher_windows.lua"))())
            publisher_command = runtime.store.windows.command(publisher) .. ' "' .. transaction .. '"'
        else
            local launch = assert(loadfile(module_dir .. "mcp_reaper_render_publisher.lua"))
            write(publisher_launcher, launch(module_dir, transaction, binding,
                runtime.store.bridge_version, json, shell_quote))
            publisher_command = '/bin/sh "' .. publisher_launcher .. '"'
        end
        publisher_attempted = true
        local worker_started
        if windows then worker_started = runtime.store.windows.launch(publisher_command)
        else worker_started = reaper.ExecProcess(publisher_command, -1) end
        check(worker_started ~= nil and (windows or worker_started ~= ""),
            "Could not start the render publication worker.")
        local startup_deadline = reaper.time_precise() + (windows and 15 or 5)
        repeat
            local state, detail = publication_status()
            if state == "ready" then break end
            check(not state, "Render output preflight failed: " .. (detail or "no settlement"))
            if mcp.cancelled() then stop_publication(); return end
            check(reaper.time_precise() < startup_deadline,
                "Render output preflight did not settle. Check the installed executable and publisher.log.")
            mcp.sleep(0.025)
        until false
        if mcp.cancelled() then stop_publication(); return end
        check(not reaper.file_exists(snapshot), "The private render snapshot already exists.")
        snapshot_created = true
        reaper.Main_SaveProjectEx(project, snapshot, 0)
        check(file_size(snapshot), "REAPER could not save the render project snapshot.")
        local header = read(snapshot, 1024 * 1024) or ""
        local wildcard = header:match("\n  RENDER_PATTERN [^\r\n]+") ~= nil
        local render_file
        if multi then
            check(wildcard, "The saved render snapshot did not preserve the wildcard render pattern.")
            render_file = stage_dir
        elseif wildcard then
            render_file = stage_dir
        else
            render_file = plan[1].staged
        end
        stage_snapshot(snapshot, render_file, stage_dir, project_name)
        if multi then
            write(manifest, table.concat(relative, "\n") .. "\n")
        end
        write(launcher, worker_script(executable, ini, resources, profile, snapshot,
            multi and stage_dir or plan[1].staged, plan[1].target, status, cancel,
            log, lock, deadline, owner, multi and manifest or nil))
        local command = windows
            and runtime.store.windows.command(launcher)
            or ('/bin/sh "' .. launcher .. '"')
        mark_owner("launching")
        -- A failed/throwing ExecProcess can be ambiguous once asked to launch.
        write(tx_path("renderer"), "")
        launch_attempted = true
        local started
        if windows then started = runtime.store.windows.launch(command)
        else started = reaper.ExecProcess(command, -1) end
        check(started ~= nil and (windows or started ~= ""), "REAPER could not start the render worker.")
        mark_owner("running", {launched_unix_ms = os.time() * 1000})
        local code, digests, cancel_time
        repeat
            mcp.sleep(0.1, nil, cancel_time and "Waiting for the render worker to stop" or "Rendering in a separate REAPER process")
            if mcp.cancelled() and not cancel_time then
                write(cancel, "cancel")
                write(tx_path("cancel"), "")
                cancel_time = reaper.time_precise()
            end
            code, digests = read_settlement()
            check(code or not cancel_time or reaper.time_precise() - cancel_time < 10,
                "The render worker did not confirm cancellation within ten seconds.")
        until code
        settle()
        if mcp.cancelled() then stop_publication(); return end
        if code ~= 0 then
            stop_publication()
            for _, path in ipairs({log, log .. ".err"}) do
                local diagnostic = read(path, 4096)
                if diagnostic and diagnostic ~= "" then mcp.log(common.utf8_string(diagnostic)) end
            end
            error("The native REAPER render worker failed with status " .. code .. ".", 0)
        end
        check(#digests == #plan, "The render worker did not report every predicted output.")
        local added = json.array()
        for index, row in ipairs(plan) do
            if index % 8 == 1 then
                mcp.sleep(0)
                if mcp.cancelled() then stop_publication(); return end
            end
            local verified, metadata = pcall(verify_output, row.staged, digests[index])
            if not verified then stop_publication(); error(metadata, 0) end
            added[index] = prepare_artifact(row.target, metadata)
        end
        local result = multi and {artifacts = added, count = #added} or {artifact = added[1]}
        mcp.sleep(0, nil, "Preparing the render result")
        if mcp.cancelled() then stop_publication(); return end
        local prepared, problem = pcall(runtime.prepare_render_result,
            native_job, tx_path("candidate.json"), token, result)
        if not prepared then stop_publication(); error(problem, 0) end
        write(tx_path("go"), "")
        local wait_deadline = reaper.time_precise() + math.max(0, deadline - os.time()) + 5
        repeat
            local state, detail = publication_status()
            if state == "committed" or (state == "uncertain" and runtime.check_render_commit(native_job)) then
                for _, metadata in ipairs(added) do register_artifact(project, metadata) end
                return
            elseif state == "failed" then
                native_job.render_publication, job.render_transaction = nil, nil
                if mcp.cancelled() then return end
                error("Render publication failed: " .. detail, 0)
            elseif state == "uncertain" then
                error("Render publication outcome is uncertain; staging retained: " .. detail, 0)
            end
            if mcp.cancelled() then write(tx_path("cancel"), "") end
            check(reaper.time_precise() < wait_deadline,
                "Render publication did not settle; staging retained.")
            mcp.sleep(0.025)
        until false
    end)
end

function tools.read_render_artifact(project, args)
    common.check_revision(project, args.expected_revision)
    local id = common.guid(args.artifact_id)
    local artifact = common.render_find_artifact(project, id)
    check(artifact, "The render artifact is unavailable in this project or has expired.")
    local offset, limit = args.offset_bytes or 0, args.limit_bytes or 65536
    check(common.integer(offset, 0, artifact.bytes) and common.integer(limit, 1, 65536), "Invalid artifact byte range.")
    local file = io.open(artifact.path, "rb")
    check(file, "The rendered artifact file is unavailable.")
    local ok, data = pcall(function()
        check(file:seek("end") == artifact.bytes and file:seek("set", offset) == offset,
            "The rendered artifact changed since verification.")
        local count = math.min(limit, artifact.bytes - offset)
        local data = count == 0 and "" or file:read(count)
        check(data and #data == count, "The rendered artifact could not be read.")
        return data
    end)
    file:close()
    if not ok then error(data, 0) end
    local hex = data:gsub(".", function(byte) return string.format("%02x", byte:byte()) end)
    return {artifact_id = id, offset_bytes = offset, total_bytes = artifact.bytes, data_hex = hex,
        eof = offset + #data == artifact.bytes}
end

return tools
