local json, check, common, item, runtime = ...
local tools = {}
local windows = package.config:sub(1, 1) == "\\"
local separator = windows and "\\" or "/"
local artifact_ttl = 3600
local max_artifacts = 32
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

local function targets(project)
    local _, expanded = reaper.GetSetProjectInfo_String(project, "RENDER_TARGETS", "", false)
    local rows = json.array()
    for path in (expanded or ""):gmatch("[^;]+") do
        check(#rows < 64 and #path <= 4096, "Render target list exceeds the bridge's size limit.")
        rows[#rows + 1] = common.utf8_string(path)
    end
    return rows
end

local function render_state(project)
    local properties = {}
    for key, setting in pairs(settings) do properties[key] = read_setting(project, setting) end
    return item.result(project, {settings = properties, targets = targets(project)})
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
            local parent = path and path:match("^(.*[/\\])")
            check(parent, "Save the project in a local directory before starting a managed render.")
            return parent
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

local function decode_settlement(body, binding)
    if not body or body:sub(1, #binding) ~= binding then return nil end
    local code, digest = body:sub(#binding + 1):match("^exit_code=(%-?%d+)\nsha256=([0-9a-f]*)\n$")
    local exit_code = tonumber(code)
    if not exit_code or not common.integer(exit_code, -2147483648, 2147483647)
        or tostring(exit_code) ~= code then return nil end
    if (exit_code == 0 and #digest ~= 64) or (exit_code ~= 0 and digest ~= "") then return nil end
    return exit_code, digest
end

local function worker_script(executable, ini, resources, profile, snapshot, staged, target, status, cancel, log,
        lock, deadline, owner)
    local args = {executable, ini, resources, profile, snapshot, staged, target, status, cancel, log, lock,
        tostring(deadline), worker_binding(owner)}
    if windows then
        for index, value in ipairs(args) do args[index] = powershell_quote(value) end
        return "\239\187\191" .. "$exe,$ini,$resources,$profile,$snapshot,$stage,$target,$statusFile,$cancel,$log,$lock,$deadline,$binding = "
            .. table.concat(args, ",") .. [[

if ($args[0] -eq 'publish') {
    try { [IO.File]::Move($stage, $target); exit 0 } catch { exit 1 }
}
$ErrorActionPreference = 'Stop'
$binding = $binding.Replace("`r`n", "`n")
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
$process = $null
$launchAttempted = $false
$exited = $false
$lockPublished = $false
$profileCreated = $false
try {
    if (Test-Path -LiteralPath $cancel) { throw "Render cancelled." }
    if (Test-Path -LiteralPath $profile) { throw "Render profile already exists." }
    New-Item -ItemType Directory -Path $profile | Out-Null
    $profileCreated = $true
    $workerIni = Join-Path $profile "reaper.ini"
    Copy-Item -LiteralPath $ini -Destination $workerIni -ErrorAction Stop
    Get-ChildItem -LiteralPath $resources -File |
        Where-Object { $_.Name -match '^reaper-(vstplugins|clap|fxoptions|install-rev)' } |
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
    if ($code -eq 0) {
        $digest = (Get-FileHash -LiteralPath $stage -Algorithm SHA256).Hash.ToLowerInvariant()
    }
} catch {
    $failure = $_
    $code = 1
    $digest = ""
    if ($null -ne $process -and -not $exited) {
        try { if (-not $process.HasExited) { $process.Kill() } } catch {}
        try { $exited = $process.WaitForExit(3000) } catch {}
    }
    try { $failure | Out-File -LiteralPath ($log + ".err") -Append } catch {}
}
if ($launchAttempted -and (-not $exited -or -not $lockPublished)) { exit 1 }
if ($profileCreated) {
    try {
        $entry = Get-Item -LiteralPath $profile -Force
        if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Render profile identity changed." }
        Remove-Profile $profile
    } catch { exit 1 }
}
Publish-Record $statusFile "exit_code=$code`nsha256=$digest`n"
]]
    end
    local names = {"exe", "ini", "resources", "profile", "snapshot", "stage", "target", "status_file",
        "cancel", "log", "lock", "deadline", "binding"}
    for index, value in ipairs(args) do args[index] = names[index] .. "=" .. shell_quote(value) end
    return table.concat(args, "\n") .. [[

if [ "$1" = publish ]; then
    # The single-target link utility fails atomically if the destination already exists.
    exec link "$stage" "$target"
fi
code=1
digest=
umask 077
publish_record() {
    path=$1
    shift
    (set -C; { printf '%s' "$binding" && printf '%s\n' "$@"; } >"$path.tmp") &&
        link "$path.tmp" "$path"
}
profile_created=no
if [ ! -e "$cancel" ] && mkdir "$profile"; then
    profile_created=yes
fi
if [ "$profile_created" = yes ] && cp -- "$ini" "$profile/reaper.ini"; then
    for cache in "$resources"/reaper-vstplugins*.ini "$resources"/reaper-clap*.ini \
            "$resources"/reaper-fxoptions.ini "$resources"/reaper-install-rev.txt; do
        if [ -f "$cache" ]; then cp -- "$cache" "$profile/"; fi
    done
    for name in Effects Presets presets Data UserPlugins; do
        if [ -d "$resources/$name" ]; then ln -s "$resources/$name" "$profile/$name"; fi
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
    if [ "$code" -eq 0 ] && [ -f "$stage" ]; then
        if command -v sha256sum >/dev/null 2>&1; then
            digest=$(sha256sum <"$stage")
        elif command -v shasum >/dev/null 2>&1; then
            digest=$(shasum -a 256 <"$stage")
        fi
    fi
fi
if [ "$profile_created" = yes ]; then rm -rf -- "$profile" || exit 1; fi
digest=${digest%% *}
if [ "$code" -eq 0 ] && [ "${#digest}" -ne 64 ]; then code=1; digest=; fi
# The launcher leaves the lock in place and publishes the proof as its last write.
publish_record "$status_file" "exit_code=$code" "sha256=$digest"
]]
end

local function stage_snapshot(snapshot, staged_output, stage_dir)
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

local function render_target(project)
    local directory = read_setting(project, settings.directory)
    item.absolute_path(directory)
    check(not directory:find("[\r\n;]"), "Render directory cannot contain semicolons or line breaks.")
    local pattern = read_setting(project, settings.pattern)
    check(pattern ~= "" and pattern ~= "." and pattern ~= ".." and not pattern:find("[/\\$;\r\n]"),
        "Managed rendering requires a literal single-file render pattern.")
    local rows = targets(project)
    check(#rows == 1, "Managed rendering requires exactly one predicted output path.")
    local target = item.absolute_path(rows[1])
    check(not file_size(target) and not reaper.file_exists(target), "Render target already exists.")
    return target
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
        return {format = common.utf8_string(reaper.GetMediaSourceType(source, "") or ""), length_seconds = length,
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

local function add_artifact(project, path, metadata)
    local id = common.guid(reaper.genGuid())
    metadata.artifact_id, metadata.path = id, path
    metadata.expires_unix = os.time() + artifact_ttl
    prune_artifacts()
    artifacts[id] = {artifact_id = id, project_id = runtime.project_id(project), path = path,
        bytes = metadata.bytes, sha256 = metadata.sha256, format = metadata.format,
        sample_rate = metadata.sample_rate, channels = metadata.channels,
        frame_count = metadata.frame_count, length_seconds = metadata.length_seconds,
        expires_unix = metadata.expires_unix}
    return metadata
end

-- Internal producer seam for offline tests and artifact export. The bridge
-- dispatches only named entries from the returned tools table.
common.render_add_artifact = add_artifact
common.render_worker_script = worker_script

function tools.start_render(project, args)
    common.check_revision(project, args.expected_revision, true)
    local target = render_target(project)
    local executable, parent = install_dir(), project_dir(project)
    local ini, resources = reaper.get_ini_file(), reaper.GetResourcePath()
    check(ini and reaper.file_exists(ini), "Could not locate the current native REAPER configuration.")
    local duration = args.deadline_seconds or 600
    return runtime.start_native_job(project, {deadline_seconds = duration, read_only = true,
        cooperative_cancel = true}, function(mcp)
        common.check_revision(project, args.expected_revision, true)
        check(target == render_target(project), "The predicted render target changed before starting.")
        local token = "mcp-render-" .. reaper.genGuid():gsub("[{}%-]", "")
        local snapshot = parent .. "." .. token .. ".rpp"
        local base = runtime.directory .. separator .. token
        local launcher, status, cancel, log = base .. (windows and ".ps1" or ".sh"), base .. ".done", base .. ".cancel", base .. ".log"
        local lock = base .. ".lock"
        local profile = base .. ".profile"
        local directory, basename = target:match("^(.*[/\\])([^/\\]+)$")
        check(directory and basename and not target:find('["\r\n]'), "Unsupported native render path.")
        local stage_dir = directory .. "." .. token
        local staged = stage_dir .. separator .. basename
        check(not launcher:find('["\r\n]'), "Bridge directory contains a character unsupported by the render launcher.")
        local job = mcp.artifact_job and mcp.artifact_job.record
        local project_id = runtime.project_id(project)
        check(job and job.job_id and job.instance_id == runtime.instance_id
            and job.session_id == runtime.session_id and job.project_id == project_id,
            "The render worker requires an active job in its own project and session.")
        local owner = {
            version = 2, token = token, instance_id = runtime.instance_id,
            session_id = runtime.session_id, project_id = project_id,
            job_id = job.job_id, created_unix_ms = os.time() * 1000,
            state = "prepared",
            known_files = json.array({token .. (windows and ".ps1" or ".sh"), token .. ".done",
                token .. ".done.tmp", token .. ".cancel", token .. ".cancel.abandon", token .. ".log",
                token .. ".log.err", token .. ".lock", token .. ".lock.tmp", token .. ".profile"}),
        }
        local binding = worker_binding(owner)
        local function read_settlement()
            return decode_settlement(read(status, #binding + 128), binding)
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
        local launch_attempted = false
        local function settle()
            mark_owner("settled", {worker_stopped = true, status_seen = true,
                worker_exit_unix_ms = os.time() * 1000})
        end
        mcp.finally(function()
            if launch_attempted then
                if not read_settlement() then
                    write(cancel, "cancel")
                    return
                end
                if owner.state ~= "settled" then settle() end
            end
            for _, path in ipairs({snapshot, snapshot .. ".stage", launcher, status, status .. ".tmp", cancel,
                cancel .. ".abandon",
                log, log .. ".err", lock, lock .. ".tmp", staged, staged .. ".reapeaks", stage_dir}) do os.remove(path) end
            if not owner_exists() then os.remove(render_owner_path(token)) end
        end)
        check(reaper.RecursiveCreateDirectory(stage_dir, 0) > 0, "Could not create a private render staging directory.")
        reaper.Main_SaveProjectEx(project, snapshot, 0)
        check(file_size(snapshot), "REAPER could not save the render project snapshot.")
        stage_snapshot(snapshot, staged, stage_dir)
        write(launcher, worker_script(executable, ini, resources, profile, snapshot, staged, target, status, cancel,
            log, lock, os.time() + math.ceil(duration) + 10, owner))
        local command = windows and 'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' or '/bin/sh "'
        command = command .. launcher .. '"'
        mark_owner("launching")
        -- A failed/throwing ExecProcess can be ambiguous once asked to launch.
        launch_attempted = true
        local started = reaper.ExecProcess(command, -1)
        check(started ~= nil and started ~= "", "REAPER could not start the render worker.")
        mark_owner("running", {launched_unix_ms = os.time() * 1000})
        local code, digest, cancel_time
        repeat
            mcp.sleep(0.1, nil, cancel_time and "Waiting for the render worker to stop" or "Rendering in a separate REAPER process")
            if mcp.cancelled() and not cancel_time then
                write(cancel, "cancel")
                cancel_time = reaper.time_precise()
            end
            code, digest = read_settlement()
            check(code or not cancel_time or reaper.time_precise() - cancel_time < 10,
                "The render worker did not confirm cancellation within ten seconds.")
        until code
        settle()
        if mcp.cancelled() then return end
        if code ~= 0 then
            for _, path in ipairs({log, log .. ".err"}) do
                local diagnostic = read(path, 4096)
                if diagnostic and diagnostic ~= "" then mcp.log(common.utf8_string(diagnostic)) end
            end
            error("The native REAPER render worker failed with status " .. code .. ".", 0)
        end
        local metadata = verify_output(staged, digest)
        local published = reaper.ExecProcess(command .. " publish", 2000)
        check(published and published:match("^0[\r\n]") and file_size(target) == metadata.bytes,
            "Could not publish the staged render without overwriting an existing file.")
        return {artifact = add_artifact(project, target, metadata)}
    end)
end

function tools.read_render_artifact(project, args)
    common.check_revision(project, args.expected_revision)
    local id = common.guid(args.artifact_id)
    local artifact = artifacts[id]
    check(artifact and artifact.expires_unix > os.time() and artifact.project_id == runtime.project_id(project),
        "The render artifact is unavailable in this project or has expired.")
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
