-- Runs in Windows PowerShell, outside REAPER's deferred callback.
return [==[
$ErrorActionPreference = 'Stop'
$encoding = New-Object Text.UTF8Encoding($false, $true)
$files = New-Object McpWindowsFiles
$inputs = New-Object 'Collections.Generic.List[IDisposable]'
$installLock = @{mutex=$null; held=$false}
$directory = $null
$owner = $null
$process = $null
$dispatchAttempted = $false
$exitCode = $null

function Hash([byte[]]$Bytes) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($Bytes)).Replace('-', '').ToLowerInvariant() }
    finally { $sha.Dispose() }
}
function Digest($Value) { return $Value -is [string] -and $Value -cmatch '\A[0-9a-f]{64}\z' }
function Hex32($Value) { return $Value -is [string] -and $Value -cmatch '\A[0-9a-f]{32}\z' }
function Keys($Object, [string[]]$Names) {
    if ($Object -isnot [pscustomobject]) { return $false }
    $actual = @($Object.PSObject.Properties.Name)
    if ($actual.Count -ne $Names.Count) { return $false }
    foreach ($name in $actual) { if ($name -cnotin $Names) { return $false } }
    return $true
}
function Same-Build($Left, $Right) {
    return (Keys $Left @('version','target','source_commit','source')) -and
        $Left.version -ceq $Right.version -and $Left.target -ceq $Right.target -and
        $Left.source_commit -ceq $Right.source_commit -and
        (Keys $Left.source @('kind','sha256','base_commit','dirty')) -and
        $Left.source.kind -ceq $Right.source.kind -and $Left.source.sha256 -ceq $Right.source.sha256 -and
        $Left.source.base_commit -ceq $Right.source.base_commit -and
        $Left.source.dirty -is [bool] -and $Left.source.dirty -ceq $Right.source.dirty
}
function Same-Strings($Left, $Right, [string[]]$Names) {
    if (!(Keys $Left $Names) -or !(Keys $Right $Names)) { return $false }
    foreach ($name in $Names) {
        $leftValue = $Left.$name
        $rightValue = $Right.$name
        if ($leftValue -isnot [string] -or $rightValue -isnot [string]) { return $false }
        if (-not [string]::Equals($leftValue, $rightValue, [StringComparison]::Ordinal)) { return $false }
    }
    return $true
}
function Same-Owner($Left, $Right) {
    return Same-Strings $Left $Right @('instance_id','session_id','project_id','job_id')
}
function Same-InstallOwner($Left, $Right) {
    return Same-Strings $Left $Right @('kind','install_id','resource_identity')
}
function Read-Bounded($Stream, [int]$Limit) {
    $before = [McpWindowsFiles]::Identity($Stream.SafeFileHandle, $false)
    if ($before.Length -lt 1 -or $before.Length -gt $Limit) {
        throw 'A verification input exceeds its size limit or is empty.'
    }
    $bytes = New-Object byte[] ([int]$before.Length)
    $offset = 0
    while ($offset -lt $bytes.Length) {
        $count = $Stream.Read($bytes, $offset, $bytes.Length - $offset)
        if ($count -eq 0) { throw 'A verification input became shorter.' }
        $offset += $count
    }
    $after = [McpWindowsFiles]::Identity($Stream.SafeFileHandle, $false)
    if ($Stream.ReadByte() -ne -1 -or $before.Stamp -cne $after.Stamp) { throw 'A verification input changed.' }
    return ,$bytes
}
function Read-Input([string]$Path, [string]$Base, [int]$Limit, [bool]$Optional = $false) {
    $stream = $files.ReadFile($Path, $Base, 1, $Optional)
    if ($null -eq $stream) { return $null }
    $inputs.Add($stream)
    return ,(Read-Bounded $stream $Limit)
}
function Close-Inputs {
    foreach ($entry in $inputs) { $entry.Dispose() }
    $inputs.Clear()
    # Once the verified image has started, release the installation's
    # directory handles too. A read-only pin on the resource directory
    # prevents REAPER from renaming its project and configuration files.
    $files.Dispose()
    if ($installLock.held) { $installLock.mutex.ReleaseMutex(); $installLock.held = $false }
}
function Publish-File([string]$Name, [string]$Part, [string]$Text) {
    $files.Publish($directory, $Part, $Name, $encoding.GetBytes($Text), $true)
}
function Publish-Error([string]$Message) {
    if ($null -eq $owner -or $null -eq $directory) { return }
    if (!$Message) { $Message = 'The Windows artifact worker could not be verified.' }
    if ($Message.Length -gt 500) { $Message = $Message.Substring(0, 500) }
    $record = @{protocol = $Protocol; event = 'error'; owner = $owner;
        code = 'worker_unavailable'; message = $Message}
    try { Publish-File 'error.json' '.error.json.tmp' (ConvertTo-Json -Compress -InputObject $record) } catch {}
}
function Read-Control([string]$Name, [bool]$Optional) {
    $stream = $files.ReadFileTransient((Join-Path $directory $Name), $Bridge, 2)
    if ($null -eq $stream) { return $null }
    try { return ConvertFrom-Json -InputObject $encoding.GetString((Read-Bounded $stream 16384)) }
    finally { $stream.Dispose() }
}
function Cancelled {
    $request = Read-Control 'cancel.json' $true
    return $null -ne $request -and $request.protocol -eq $Protocol -and $request.event -ceq 'cancel' -and
        (Same-Owner $request.owner $owner)
}
function Manifest-Hash($Rows) {
    $names = [string[]]@($Rows.Keys)
    [Array]::Sort($names, [StringComparer]::Ordinal)
    $encoded = foreach ($name in $names) {
        $row = $Rows[$name]
        '{"destination":"' + $name + '","kind":"' + $row.kind + '","sha256":"' + $row.sha256 + '"}'
    }
    return Hash ($encoding.GetBytes('{"files":[' + ($encoded -join ',') +
        '],"name":"mcp-reaper","schema_version":1,"version":"' + $Version + '"}'))
}
function Verify-Installation {
    $source = $files.Directory([IO.Path]::GetFullPath($SourceInput), $false, $false)
    $resource = $null
    if ($ResourceInput) { $resource = [McpWindowsFiles]::FullPath($ResourceInput) }
    $installed = $resource -and $source.Equals((Join-Path $resource 'Scripts\mcp-reaper'),
        [StringComparison]::OrdinalIgnoreCase)
    if ($installed) {
        $resource = $files.Directory($resource, $false, $false)
        $identity = Hash ($encoding.GetBytes($resource.ToLowerInvariant()))
        $installLock.mutex = New-Object Threading.Mutex($false, "Global\mcp-reaper-install-$identity")
        try { $installLock.held = $installLock.mutex.WaitOne(0) }
        catch [Threading.AbandonedMutexException] { $installLock.held = $true }
        if (!$installLock.held) { throw 'The worker installation is being changed.' }
        $transactions = $files.Directory((Join-Path $resource '.mcp-reaper\transactions'), $false, $true)
        if ($transactions) {
            $transactionEntries = [IO.Directory]::EnumerateFileSystemEntries($transactions).GetEnumerator()
            try {
                if ($transactionEntries.MoveNext()) { throw 'The resource has an unresolved installation transaction.' }
            } finally { $transactionEntries.Dispose() }
        }
        $base = $source
    } else {
        if ($null -ne (Read-Input (Join-Path $source 'artifact-worker.json') $source 16384 $true)) {
            throw 'An installed worker manifest must occupy the installed source directory.'
        }
        $base = $files.Directory([IO.Path]::GetDirectoryName($source), $false, $false)
    }
    $manifestPath = Join-Path $base 'artifact-worker.json'
    $manifestBytes = Read-Input $manifestPath $base 16384
    $manifestHash = Hash $manifestBytes
    $manifest = ConvertFrom-Json -InputObject $encoding.GetString($manifestBytes)
    $fields = @('schema_version','kind','worker_protocol','bridge_version','target','sha256','bytes','owner','path','build')
    if ($installed -and ('bridge_manifest_sha256' -cin $manifest.PSObject.Properties.Name)) {
        $fields += 'bridge_manifest_sha256'
    }
    if (!(Keys $manifest $fields) -or $manifest.schema_version -ne 1 -or
        $manifest.kind -cne 'mcp-reaper-artifact-worker' -or
        $manifest.worker_protocol -ne $Protocol -or $manifest.bridge_version -cne $Version -or
        $manifest.target -cne $Target -or !(Digest $manifest.sha256) -or
        $manifest.bytes -isnot [ValueType] -or $manifest.bytes -lt 1 -or $manifest.bytes -gt 134217728) {
        throw 'The artifact worker manifest schema, protocol, build, target or digest is invalid.'
    }
    $relative = $manifest.path
    if ($relative -isnot [string] -or $relative.Length -gt 4096 -or
        $relative -cnotmatch '\A(?:[a-zA-Z0-9_.-]+/){0,63}mcp-reaper(?:-worker)?\.exe\z' -or
        ($relative -split '/' | Where-Object { $_ -in @('.', '..') -or $_.EndsWith('.') })) {
        throw 'The artifact worker executable path is unsafe.'
    }
    if ($installed) {
        if ($manifest.owner.kind -ceq 'mcp-reaper-install') {
            if (!(Keys $manifest.owner @('kind','install_id','resource_identity')) -or
                $manifest.owner.resource_identity -cne $identity -or
                $manifest.owner.install_id -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9_.:/-]{0,159}\z' -or
                $relative -cne 'bin/mcp-reaper.exe') { throw 'The installed worker manifest owner or path is invalid.' }
        } elseif ($manifest.owner.kind -ceq 'reaper-package') {
            if (!(Keys $manifest.owner @('kind','name')) -or $manifest.owner.name -cne 'mcp-reaper' -or
                $relative -cne 'bin/mcp-reaper.exe') { throw 'The installed package worker manifest owner or path is invalid.' }
        } else {
            throw 'The installed worker manifest owner or path is invalid.'
        }
    } elseif (!(Keys $manifest.owner @('kind','name')) -or $manifest.owner.kind -cne 'package-archive' -or
        $manifest.owner.name -cne 'mcp-reaper') { throw 'The archive worker manifest owner is invalid.' }
    $executable = Join-Path $base $relative.Replace('/', '\')
    $binary = Read-Input $executable $base 134217728
    $digest = Hash $binary
    if ($binary.Length -ne $manifest.bytes -or $digest -cne $manifest.sha256) {
        throw 'The artifact worker executable size or digest does not match its manifest.'
    }
    $pe = if ($binary.Length -ge 64) { [BitConverter]::ToInt32($binary, 60) } else { -1 }
    if ($pe -lt 64 -or $pe -gt $binary.Length - 26 -or [BitConverter]::ToUInt16($binary, 0) -ne 0x5a4d -or
        [BitConverter]::ToUInt32($binary, $pe) -ne 0x4550 -or
        [BitConverter]::ToUInt16($binary, $pe + 4) -ne $Machine -or
        [BitConverter]::ToUInt16($binary, $pe + 24) -ne 0x20b) {
        throw 'The artifact worker executable architecture does not match its target.'
    }
    $build = ConvertFrom-Json -InputObject ([McpWindowsFiles]::Marker($binary, 'MCP_REAPER_BUILD_IDENTITY_V1', $true))
    if (!(Keys $build @('schema_version','version','target','source')) -or $build.schema_version -ne 1 -or
        $build.version -cne $Version -or $build.target -cne $Target -or
        !(Keys $build.source @('kind','sha256','base_commit','dirty')) -or
        $build.source.kind -cne 'git-worktree-sha256-v2' -or !(Digest $build.source.sha256) -or
        ($null -ne $build.source.base_commit -and $build.source.base_commit -cnotmatch '\A[0-9a-f]{40}\z') -or
        $build.source.dirty -isnot [bool]) { throw 'The embedded worker build identity is invalid.' }
    $expectedBuild = @{version = $Version; target = $Target; source_commit = $build.source.base_commit;
        source = $build.source}
    if (!(Same-Build $manifest.build $expectedBuild)) { throw 'The manifest build identity does not match the binary.' }
    $embedded = [McpWindowsFiles]::DigestMarker($binary, 'MCP_REAPER_BRIDGE_MANIFEST_V1')
    if ($null -ne $embedded -and !(Digest $embedded)) { throw 'The embedded bridge manifest digest is invalid.' }
    $rows = @{}
    if ($installed -and $manifest.owner.kind -ceq 'mcp-reaper-install') {
        $mainBytes = Read-Input (Join-Path $resource '.mcp-reaper\install-receipt.json') $resource 16384
        $workerBytes = Read-Input (Join-Path $resource '.mcp-reaper\artifact-worker-receipt.json') $resource 16384
        $main = ConvertFrom-Json -InputObject $encoding.GetString($mainBytes)
        $receipt = ConvertFrom-Json -InputObject $encoding.GetString($workerBytes)
        if (!(Keys $main @('schema_version','install_id','resource_identity','package_version',
                'manifest_sha256','startup','owned_files','source')) -or $main.schema_version -ne 1 -or
            $main.install_id -cne $manifest.owner.install_id -or $main.resource_identity -cne $identity -or
            $main.package_version -cne $Version -or !(Digest $main.manifest_sha256) -or
            $main.startup -isnot [pscustomobject] -or $main.owned_files -isnot [array] -or
            $main.owned_files.Length -lt 1 -or $main.owned_files.Length -gt 1024 -or
            !(Keys $main.source @('schema_version','kind','bridge_version','worker_protocol','target',
                'manifest_sha256','executable_sha256','build')) -or
            $main.source.schema_version -ne 1 -or $main.source.kind -cne 'artifact-worker' -or
            $main.source.bridge_version -cne $Version -or $main.source.worker_protocol -ne $Protocol -or
            $main.source.target -cne $Target -or $main.source.manifest_sha256 -cne $manifestHash -or
            $main.source.executable_sha256 -cne $digest -or !(Same-Build $main.source.build $expectedBuild)) {
            throw 'The main installation receipt does not match the worker binding.'
        }
        if (!(Keys $receipt @('schema_version','kind','install_id','resource_identity','bridge_version',
                'worker_protocol','target','manifest_path','manifest_sha256','executable_path','executable_sha256',
                'build','owner')) -or $receipt.schema_version -ne 1 -or
            $receipt.kind -cne 'mcp-reaper-artifact-worker-receipt' -or $receipt.install_id -cne $main.install_id -or
            $receipt.resource_identity -cne $identity -or $receipt.bridge_version -cne $Version -or
            $receipt.worker_protocol -ne $Protocol -or $receipt.target -cne $Target -or
            $receipt.manifest_path -cne 'Scripts/mcp-reaper/artifact-worker.json' -or
            $receipt.manifest_sha256 -cne $manifestHash -or $receipt.executable_path -cne 'Scripts/mcp-reaper/bin/mcp-reaper.exe' -or
            $receipt.executable_sha256 -cne $digest -or !(Same-Build $receipt.build $expectedBuild) -or
            !(Same-InstallOwner $receipt.owner $manifest.owner)) { throw 'The worker receipt does not match the installation.' }
        foreach ($row in $main.owned_files) {
            if (!(Keys $row @('path','kind','sha256')) -or $row.path -cnotmatch
                '\AScripts/mcp-reaper/[A-Za-z0-9_-][A-Za-z0-9._-]*\.lua\z' -or
                $row.kind -cnotin @('bridge_entry','bridge_module','documentation') -or
                !(Digest $row.sha256) -or $rows.ContainsKey($row.path)) { throw 'The main receipt has an invalid owned file.' }
            if ((Hash (Read-Input (Join-Path $resource $row.path.Replace('/', '\')) $resource 4194304)) -cne $row.sha256) {
                throw 'An installed bridge module does not match the main receipt.'
            }
            $rows.Add($row.path, $row)
        }
        $modules = Manifest-Hash $rows
        if ($modules -cne $main.manifest_sha256 -or
            ('bridge_manifest_sha256' -cin $fields -and $manifest.bridge_manifest_sha256 -cne $modules) -or
            $(if ($null -ne $embedded) { $embedded -cne $modules } else { $manifest.bridge_manifest_sha256 -cne $modules })) {
            throw 'The installation does not match the complete bridge manifest.'
        }
        $generation = Hash ($encoding.GetBytes(($encoding.GetString($mainBytes), $encoding.GetString($workerBytes),
            $manifestHash, $digest) -join [char]0))
    } else {
        foreach ($module in [IO.Directory]::EnumerateFileSystemEntries($source)) {
            $name = [IO.Path]::GetFileName($module)
            if (!$name.EndsWith('.lua', [StringComparison]::OrdinalIgnoreCase)) { continue }
            if ($rows.Count -ge 1024 -or $name -cnotmatch '\A[A-Za-z0-9_-][A-Za-z0-9._-]*\.lua\z') {
                throw 'The archive has an invalid bridge module name or too many modules.'
            }
            $kind = if ($name -ceq 'mcp_reaper_bridge.lua') { 'bridge_entry' } else { 'bridge_module' }
            $rows.Add("Scripts/mcp-reaper/$name", @{kind = $kind; sha256 = Hash (Read-Input $module $source 4194304)})
        }
        if (!$embedded -or (Manifest-Hash $rows) -cne $embedded) {
            throw 'The archived bridge modules do not match the executable build manifest.'
        }
        if ($installed -and ('bridge_manifest_sha256' -cin $fields) -and $manifest.bridge_manifest_sha256 -cne $embedded) {
            throw 'The installed package manifest does not match the executable build manifest.'
        }
        $generation = if ($installed) {
            Hash ($encoding.GetBytes(($manifestHash, $digest, $embedded) -join [char]0))
        } else {
            Hash ($encoding.GetBytes(($manifestHash, $digest) -join [char]0))
        }
    }
    return @{binary = $binary; digest = $digest; path = $executable; manifest = $manifestPath; generation = $generation}
}

try {
    if ($Operation -ceq 'bridge-fs') {
        $expected = @{instance_id=$BridgeFsInstance; session_id=$BridgeFsSession}
        if (!(hex32 $expected.instance_id) -or !(hex32 $expected.session_id)) {
            throw 'Invalid bridge-fs session identity.'
        }
        $Bridge = $files.ValidateDirectory($BridgeInput, $true, $false)
        $pair = Verify-Installation
        $snapshotDirectory = $files.ValidateDirectory((Join-Path $Bridge "instances\$BridgeFsInstance"), $true, $false)
        $snapshot = Join-Path $snapshotDirectory ("bridge-fs-helper-$BridgeFsSession.exec")
        $output = $files.PrivateOutput($snapshot, $true)
        try {
            $output.Write($pair.binary, 0, $pair.binary.Length)
            $output.Flush($true)
            $snapshotIdentity = [McpWindowsFiles]::Identity($output.SafeFileHandle, $false).Stamp
        } finally { $output.Dispose() }
        $snapshotHandle = $files.ReadFileTransient($snapshot, $snapshotDirectory, 2)
        try {
            if ([McpWindowsFiles]::Identity($snapshotHandle.SafeFileHandle, $false).Stamp -cne $snapshotIdentity -or
                (Hash (Read-Bounded $snapshotHandle 134217728)) -cne $pair.digest) {
                throw 'The bridge-fs image snapshot does not contain the verified bytes.'
            }
            $info = New-Object Diagnostics.ProcessStartInfo
            $info.FileName = $snapshot
            $info.Arguments = 'bridge-fs --protocol 1 --bridge-dir "' + $Bridge + '" --instance-id ' +
                $BridgeFsInstance + ' --session-id ' + $BridgeFsSession + ' --reaper-pid ' +
                $BridgeFsPid + ' --reaper-start-filetime ' + $BridgeFsStart + ' --nonce ' + $BridgeFsNonce
            $info.UseShellExecute = $false
            $info.CreateNoWindow = $true
            $info.WorkingDirectory = $Bridge
            $info.EnvironmentVariables['PATH'] = [Environment]::SystemDirectory
            $helper = [Diagnostics.Process]::Start($info)
            if ($null -eq $helper) { throw 'The bridge-fs helper could not be started.' }
            $null = $helper.Handle
        } finally {
            $snapshotHandle.Dispose()
            Close-Inputs
        }
        # Windows keeps the executable image locked while the helper runs.
        # Scope it to this session and retire it after exit, without retaining
        # the installation mutex during the helper's lifetime.
        if ($installLock.held) { $installLock.mutex.ReleaseMutex(); $installLock.held = $false }
        try { $helper.WaitForExit() }
        finally {
            $helper.Dispose()
            try { [IO.File]::Delete($snapshot) } catch {}
        }
        exit 0
    }
    if ($Operation -ceq 'inspect') {
        [Console]::OutputEncoding = $encoding
        $pair = Verify-Installation
        ConvertTo-Json -Compress @{available=$true; path=$pair.path; manifest=$pair.manifest;
            build=$Version; target=$Target; protocol=$Protocol; generation=$pair.generation}
    } else {
        $expected = ConvertFrom-Json -InputObject $OwnerInput
        if ($Job -cnotmatch '\A([0-9a-f]{32})-[0-9a-f]{32}\z' -or
            $expected.instance_id -cne $Matches[1] -or $expected.job_id -cne $Job -or
            $expected.session_id -cnotmatch '\A[0-9a-f]{32}\z' -or $expected.project_id -cnotmatch '\A[0-9a-f]{32}\z') {
            throw 'Invalid private worker launch owner.'
        }
        $Bridge = $files.ValidateDirectory($BridgeInput, $true, $false)
        $directory = $files.ValidateDirectory((Join-Path $Bridge "instances\$($expected.instance_id)\artifact-workers-v1\$Job"),
            $true, $false)
        $request = Read-Control 'request.json' $false
        if ($request.protocol -ne $Protocol -or $request.event -cne 'capture' -or !(Same-Owner $request.owner $expected)) {
            throw 'The private worker request does not match the independent launch owner.'
        }
        $owner = $expected
        if (Cancelled) { throw 'The artifact worker was cancelled before launch.' }
        $pair = Verify-Installation
        $snapshot = Join-Path $directory 'worker.exec'
        $output = $files.PrivateOutput($snapshot, $true)
        try {
            $output.Write($pair.binary, 0, $pair.binary.Length)
            $output.Flush($true)
            $snapshotIdentity = [McpWindowsFiles]::Identity($output.SafeFileHandle, $false).Stamp
        } finally { $output.Dispose() }
        $snapshotHandle = $files.ReadFileTransient($snapshot, $Bridge, 2)
        try {
            if ([McpWindowsFiles]::Identity($snapshotHandle.SafeFileHandle, $false).Stamp -cne $snapshotIdentity -or
                (Hash (Read-Bounded $snapshotHandle 134217728)) -cne $pair.digest) {
                throw 'The image snapshot does not contain the verified bytes.'
            }
            if (Cancelled) { throw 'The artifact worker was cancelled before launch.' }
            $info = New-Object Diagnostics.ProcessStartInfo
            $info.FileName = $snapshot
            $info.Arguments = 'artifact-worker --supervised --bridge-dir "' + $Bridge + '" --job-id "' + $Job + '"'
            $info.UseShellExecute = $false
            $info.CreateNoWindow = $true
            $info.WorkingDirectory = $directory
            $info.EnvironmentVariables['PATH'] = [Environment]::SystemDirectory
            $dispatchAttempted = $true
            $process = [Diagnostics.Process]::Start($info)
            if ($null -eq $process) { throw 'No exact worker process handle was returned.' }
            $null = $process.Handle
        } finally {
            $snapshotHandle.Dispose()
            Close-Inputs
        }
        $cancel = $null
        $killed = $false
        while (!$process.WaitForExit(100)) {
            if ($null -eq $cancel) {
                try { if (Cancelled) { $cancel = [Diagnostics.Stopwatch]::StartNew() } } catch {}
            }
            if (!$killed -and $null -ne $cancel -and $cancel.Elapsed.TotalSeconds -ge 2) {
                $process.Kill()
                $killed = $true
            }
        }
        $exitCode = $process.ExitCode
    }
} catch {
    if ($Operation -ceq 'inspect') {
        ConvertTo-Json -Compress @{available=$false; code='worker_unavailable'; message=$_.Exception.Message}
    } elseif ($Operation -ceq 'bridge-fs') {
        try {
            $message = [string]$_.Exception.Message
            if ($message.Length -gt 500) { $message = $message.Substring(0, 500) }
            $record = @{schema='mcp-reaper-bridge-fs-error-v1'; message=$message}
            $bytes = [Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -Compress -InputObject $record))
            $files.Publish((Join-Path $BridgeInput 'instances'), 'bridge-fs-error.part', 'bridge-fs-error.json', $bytes, $true)
        } catch {}
        exit 1
    } else {
        Publish-Error $_.Exception.Message
        if (!$dispatchAttempted -or $null -eq $process) { $exitCode = 1 }
        elseif ($null -ne $process) {
            try {
                if (!$process.HasExited) { $process.Kill() }
                if ($process.WaitForExit(3000)) { $exitCode = $process.ExitCode }
            } catch {}
        }
    }
} finally {
    Close-Inputs
    if ($null -ne $installLock.mutex) { $installLock.mutex.Dispose() }
    if ($null -ne $process) { $process.Dispose() }
    if ($null -ne $owner -and $null -ne $exitCode) {
        if ($exitCode -lt 0 -or $exitCode -gt 255) { $exitCode = 1 }
        try { Publish-File 'worker.exit' 'worker.exit.part' ($exitCode.ToString() + "`n") } catch {}
    }
    $files.Dispose()
}
]==]
