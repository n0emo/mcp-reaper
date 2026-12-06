return [==[
$files = New-Object McpWindowsFiles
$handles = @{}
$streams = New-Object 'Collections.Generic.List[IDisposable]'
$lock = $null
$marker = 'worker-cleanup.json'
function Read-Control([string]$Name, [int]$Limit) {
    if ($handles.ContainsKey($Name)) {
        $stream = New-Object IO.FileStream($handles[$Name], [IO.FileAccess]::Read)
    } else {
        $stream = $files.ReadFileTransient((Join-Path $directory $Name), $spool, 2)
        if ($null -eq $stream) { return $null }
    }
    $streams.Add($stream)
    if ($stream.Length -lt 1 -or $stream.Length -gt $Limit) { throw 'Invalid cleanup evidence.' }
    $reader = New-Object IO.StreamReader($stream, (New-Object Text.UTF8Encoding($false, $true)), $false, 1024, $true)
    try { return $reader.ReadToEnd() } finally { $reader.Dispose() }
}
function Matching-Owner($Actual) {
    if ($Actual -isnot [pscustomobject]) { return $false }
    if (@($Actual.PSObject.Properties).Count -ne 4) { return $false }
    foreach ($name in @('instance_id','session_id','project_id','job_id')) {
        $value = $Actual.$name
        $wanted = $owner.$name
        if ($value -isnot [string] -or $wanted -isnot [string]) { return $false }
        if (-not [string]::Equals($value, $wanted, [StringComparison]::Ordinal)) { return $false }
    }
    return $true
}
function Remove-Staging {
    foreach ($path in [IO.Directory]::EnumerateFileSystemEntries($directory)) {
        $name = [IO.Path]::GetFileName($path)
        if ($handles.Count -ge 32 -or ($name -cnotin @('payload','payload.part','reservation.json','staged.json',
                '.render-copy.ps1') -and
            $name -cnotmatch '\A(?:staged|reservation)\.json\.[0-9a-f]{32}\.tmp\z')) {
            throw 'Contested artifact staging entry.'
        }
        $handles.Add($name, $files.ForDeletion($path, $false))
    }
    $owned = $false
    foreach ($name in @('reservation.json','staged.json')) {
        $text = Read-Control $name 16384
        if (!$text) { continue }
        $record = ConvertFrom-Json -InputObject $text
        if ($record.version -ne 1 -or $record.artifact_id -cne $artifactId -or !(Matching-Owner $record.owner)) {
            throw 'The artifact staging owner is contested.'
        }
        $owned = $true
    }
    if (!$owned -and $handles.Count -ne 0) { throw 'No exact artifact owner proof.' }
    foreach ($name in $handles.Keys) {
        if ($name -cnotin @('reservation.json','staged.json')) {
            [McpWindowsFiles]::Delete($handles[$name])
            $handles[$name].Dispose()
        }
    }
    foreach ($name in @('staged.json','reservation.json')) {
        if ($handles.ContainsKey($name)) {
            [McpWindowsFiles]::Delete($handles[$name])
            $handles[$name].Dispose()
        }
    }
    $files.DeleteDirectory($directory)
}
try {
    $directory = $files.ValidateDirectory($targetDirectory, $true, $true)
    if ($null -eq $directory) {
        if ($remove) { return }
        throw 'Missing worker directory.'
    }
    $owner = ConvertFrom-Json -InputObject $ownerInput
    if ($artifactId) {
        $lock = $files.ExclusiveLock([IO.Path]::GetDirectoryName($directory), 'instance.lock')
        Remove-Staging
        return
    }
    if (!$unlaunched) { $lock = $files.ExclusiveLock($directory, '.worker.lock') }
    if ($remove) {
        foreach ($path in [IO.Directory]::EnumerateFileSystemEntries($directory)) {
            $name = [IO.Path]::GetFileName($path)
            if ($name -ceq '.worker.lock' -and !$unlaunched) { continue }
            if ($handles.Count -ge 4096 -or ($name -cnotin @('input.part','waveform.part','worker.sh','worker.ps1','worker.exec',
                'worker.pid','worker.pid.part','worker.exit','worker.exit.part','worker.log','worker.log.err',
                '.ready.json.tmp','.progress.json.tmp','.error.json.tmp','.finished.json.tmp','.waveform.part.tmp',
                'request.json','ready.json','sealed.json','progress.json','cancel.json','finished.json','error.json',
                $marker) -and $name -cnotmatch '\Ablock-[0-9]+\.(?:pcm|part)\z' -and
                $name -cnotmatch '\A(?:request|ready|sealed|progress|cancel|finished|error|worker-cleanup)\.json\.[0-9a-f]{32}\.tmp\z')) {
                throw 'Contested worker directory entry.'
            }
            $handles.Add($name, $files.ForDeletion($path, $false))
        }
    }
    $requestText = Read-Control 'request.json' 16384
    if ($requestText) {
        $request = ConvertFrom-Json -InputObject $requestText
        if ($request.protocol -ne 1 -or $request.event -cne 'capture' -or !(Matching-Owner $request.owner)) {
            throw 'Contested worker request.'
        }
    }
    $markerText = Read-Control $marker 16384
    if ($markerText) {
        $proof = ConvertFrom-Json -InputObject $markerText
        if ($proof.protocol -ne 1 -or $proof.event -cne 'cleanup_confirmed' -or !(Matching-Owner $proof.owner)) {
            throw 'Contested worker cleanup proof.'
        }
    }
    if ($unlaunched) {
        foreach ($name in @($marker,'worker.exit','worker.exit.part','worker.pid','worker.pid.part','worker.exec')) {
            if ($handles.ContainsKey($name)) { throw 'The worker directory contains launch evidence.' }
        }
        if ($handles.Count -ne 0 -and !$requestText) { throw 'Missing worker request for unlaunched data.' }
    } elseif (!$markerText) {
        $status = Read-Control 'worker.exit' 16
        if (!$requestText -or $status -cnotmatch '\A[0-9]{1,3}\n\z' -or [int]$status -gt 255) {
            throw 'The owned worker exit is not confirmed.'
        }
        if ($remove) {
            $part = 'worker-cleanup.json.' + $owner.session_id + '.tmp'
            if ($handles.ContainsKey($part)) {
                [McpWindowsFiles]::Delete($handles[$part])
                $handles[$part].Dispose()
                $handles.Remove($part)
            }
            $record = @{protocol=1; event='cleanup_confirmed'; owner=$owner}
            $bytes = [Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -Compress -InputObject $record))
            $files.Publish($directory, $part, $marker, $bytes, $true)
            $handles.Add($marker, $files.ForDeletion((Join-Path $directory $marker), $false))
        }
    }
    if ($remove) {
        foreach ($name in $handles.Keys) {
            if ($name -cnotin @('worker.exit', 'request.json', $marker)) {
                [McpWindowsFiles]::Delete($handles[$name])
                $handles[$name].Dispose()
            }
        }
        foreach ($name in @('worker.exit', 'request.json', $marker)) {
            if ($handles.ContainsKey($name)) {
                [McpWindowsFiles]::Delete($handles[$name])
                $handles[$name].Dispose()
            }
        }
        if ($null -ne $lock) {
            [McpWindowsFiles]::Delete($lock)
            $lock.Dispose()
            $lock = $null
        }
        $files.DeleteDirectory($directory)
    }
} finally {
    foreach ($stream in $streams) { $stream.Dispose() }
    foreach ($handle in $handles.Values) { $handle.Dispose() }
    if ($null -ne $lock) { $lock.Dispose() }
    $files.Dispose()
}
]==]
