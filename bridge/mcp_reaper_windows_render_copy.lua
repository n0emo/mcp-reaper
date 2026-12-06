return [==[
$files = New-Object McpWindowsFiles
$active = $null
$sourceStream = $null
$output = $null
$sha = $null
$stage = $null
$published = $false
$result = 'io'
$clock = [Diagnostics.Stopwatch]::StartNew()
try {
    $stage = $files.ValidateDirectory($StagePath, $true, $false)
    $active = $files.ForDeletion((Join-Path $stage '.render-copy-active'), $false)
    try {
        $source = [McpWindowsFiles]::FullPath($SourcePath)
        $sourceStream = $files.ReadFile($source, [IO.Path]::GetPathRoot($source), 0, $false)
    } catch { $result = 'path_denied' }
    if ($null -ne $sourceStream) {
        try {
            $before = [McpWindowsFiles]::Identity($sourceStream.SafeFileHandle, $false)
            if ($before.Length -ne $Size) { throw 'source_changed' }
            $sha = [Security.Cryptography.SHA256]::Create()
            $output = $files.PrivateOutput((Join-Path $stage 'payload.part'), $true)
            $remaining = $Size
            $buffer = New-Object byte[] 65536
            $cancelPath = Join-Path $stage ('reservation.json.' + $Token + '.tmp')
            while ($remaining -gt 0) {
                if ($clock.Elapsed.TotalSeconds -ge $Seconds) { throw 'deadline' }
                if ([IO.File]::Exists($cancelPath)) { throw 'cancelled' }
                $count = $sourceStream.Read($buffer, 0, [int][Math]::Min($buffer.Length, $remaining))
                if ($count -le 0) { throw 'source_changed' }
                $null = $sha.TransformBlock($buffer, 0, $count, $null, 0)
                $output.Write($buffer, 0, $count)
                $remaining -= $count
            }
            $null = $sha.TransformFinalBlock($buffer, 0, 0)
            $digest = [BitConverter]::ToString($sha.Hash).Replace('-', '').ToLowerInvariant()
            $after = [McpWindowsFiles]::Identity($sourceStream.SafeFileHandle, $false)
            if ($sourceStream.ReadByte() -ne -1 -or $before.Stamp -cne $after.Stamp -or
                $digest -cne $ExpectedDigest) { throw 'source_changed' }
            if ($clock.Elapsed.TotalSeconds -ge $Seconds) { throw 'deadline' }
            if ([IO.File]::Exists($cancelPath)) { throw 'cancelled' }
            $output.Flush($true)
            if ([McpWindowsFiles]::Identity($output.SafeFileHandle, $false).Length -ne $Size) { throw 'io' }
            $result = 'copied'
        } catch {
            if ($_.Exception.Message -cin @('source_changed','cancelled','deadline')) {
                $result = $_.Exception.Message
            }
        }
    }
} catch { $result = 'io' } finally {
    if ($null -ne $output) { $output.Dispose() }
    if ($null -ne $sha) { $sha.Dispose() }
    if ($null -ne $sourceStream) { $sourceStream.Dispose() }
    if ($null -ne $stage) {
        try {
            $record = @{version=1; token=$Token; result=$result}
            $bytes = [Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -Compress -InputObject $record))
            $files.Publish($stage, $ResultTemp, ('staged.json.' + $Token + '.tmp'), $bytes, $true)
            $published = $true
        } catch {}
        if ($published -and $null -ne $active) {
            try { [McpWindowsFiles]::Delete($active) } catch {}
        }
    }
    if ($null -ne $active) { $active.Dispose() }
    $files.Dispose()
}
]==]
