# Run with Windows PowerShell 5.1 and Lua 5.4. No REAPER installation needed.
param([string]$Lua = $env:MCP_REAPER_LUA)
$ErrorActionPreference = 'Stop'
if (!$Lua) { $Lua = 'lua.exe' }
$root = Join-Path ([IO.Path]::GetTempPath()) ('winpub-' + [guid]::NewGuid().ToString('N'))
$module = Join-Path $PSScriptRoot '..\bridge\mcp_reaper_render_publisher_windows.lua'
$worker = Join-Path $root 'publisher.ps1'
$utf8 = New-Object Text.UTF8Encoding($false)
$token = 'mcp-render-' + ('a' * 32)
$owner = @{render_transaction=$token; job_id='job'; session_id='session'; instance_id='instance'; project_id='project'}
$payload = $utf8.GetBytes('identical audio')
$hash = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($payload)).Replace('-', '')
$file = @{bytes=$payload.Length; sha256=$hash}

function Write-Record($path, $value) {
    [IO.File]::WriteAllText($path, ($value | ConvertTo-Json -Compress -Depth 5), $utf8)
}

function Test-PublicationRace([string]$scenario) {
    $dir = Join-Path $root $scenario
    $tx = Join-Path $dir 'tx'
    $output = Join-Path $dir 'output'
    $journal = Join-Path $dir 'job.json'
    $first = Join-Path $output 'first.wav'
    $second = Join-Path $output 'second.wav'
    $audio = Join-Path $tx 'audio'
    $go = Join-Path $tx 'go'
    $status = Join-Path $tx 'status'
    $events = @{lock=$null; injected=$false}
    $null = [IO.Directory]::CreateDirectory($tx)
    $null = [IO.Directory]::CreateDirectory($output)
    Write-Record $journal ($owner + @{state='running'})
    $target = switch ($scenario) {
        'device' { 'COM' + [char]0xb9 + '.wav' }
        'traversal' { '../outside.wav' }
        'stream' { 'first.wav:stream' }
        default { 'first.wav' }
    }
    $deadline = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()+15
    if ($scenario -eq 'expired') { $deadline = 1 }
    if ($scenario -eq 'existing') { [IO.File]::WriteAllBytes($first, $payload) }
    Write-Record "$tx\request.json" @{
        token=$token; binding='bound-'; directory=$output; journal=$journal
        deadline=$deadline; relative=@($target,'second.wav')
    }
    Write-Record "$tx\candidate.json" ($owner + @{state='completed'; render_files=@($file,$file)})
    $hook = [Action[string,string]]{
        param($phase, $name)
        if ($phase -eq 'checkpoint' -and [IO.File]::Exists($status) -and ![IO.File]::Exists($go)) {
            [IO.File]::WriteAllBytes("$audio\first.wav", $payload)
            [IO.File]::WriteAllBytes("$audio\second.wav", $payload)
            [IO.File]::WriteAllText($go, '')
        }
        if ($phase -eq 'before_link' -and $name -eq 'second.wav' -and $scenario -eq 'collision') {
            [IO.File]::WriteAllBytes($second, $payload)
            $events.injected = $true
        }
        if ($phase -eq 'after_link' -and $name -eq 'second.wav' -and $scenario -like 'cancel*') {
            [IO.File]::WriteAllText("$tx\cancel", '')
            $events.injected = $true
        }
        if ($phase -eq 'before_rollback_rename' -and $name -eq 'second.wav' -and $scenario -eq 'cancel-locked') {
            $events.lock = [IO.File]::OpenRead($second)
        }
        if ($phase -eq 'before_rollback_rename' -and $name -eq 'first.wav' -and $scenario -eq 'cancel-replaced') {
            [IO.File]::Delete($first)
            [IO.File]::WriteAllBytes($first, $payload)
            $events.replaced = $true
        }
        if ($phase -eq 'before_commit' -and $scenario -like 'retry-*') {
            if ($name -eq '0') {
                # Permit validation reads but deny the journal rename.
                $events.lock = [IO.File]::OpenRead($journal)
            } elseif ($name -eq '1') {
                $events.lock.Dispose()
                switch ($scenario) {
                    'retry-cancelling' { Write-Record $journal ($owner + @{state='cancelling'}) }
                    'retry-foreign' { Write-Record $journal @{state='running'; render_transaction='foreign'} }
                    'retry-replaced' {
                        [IO.File]::Delete($first)
                        [IO.File]::WriteAllBytes($first, $payload)
                    }
                }
                $events.injected = $true
            }
        }
    }
    try { [McpWindowsRenderPublisher]::PublishWithHook($tx, $hook) }
    finally { if ($events.lock) { $events.lock.Dispose() } }
    $result = [IO.File]::ReadAllText($status)
    if ($scenario -in 'device','traversal','stream','expired','existing') {
        if ([IO.File]::Exists($go) -or [IO.File]::Exists("$dir\outside.wav")) { throw "$scenario passed preflight" }
        $events.injected = $true
    }
    if ($scenario -eq 'cancel-locked') {
        if (!$events.lock -or !$result.StartsWith("bound-uncertain" + [char]10) -or
            [IO.File]::Exists($first) -or [IO.File]::ReadAllText($second) -cne 'identical audio' -or
            ![IO.Directory]::Exists($audio) -or ![IO.File]::Exists("$output\.$token\1") -or
            ([IO.File]::ReadAllText($journal) | ConvertFrom-Json).state -ne 'running') {
            throw "Locked rollback lost evidence or stranded another output ($result)"
        }
        Write-Output "Passed $scenario"
        return
    }
    if (!$events.injected -or !$result.StartsWith("bound-failed" + [char]10)) {
        throw "$scenario did not fail as expected ($result)"
    }
    if ($scenario -eq 'cancel-replaced' -and !$events.replaced) { throw 'Rollback hook missed' }
    $active = [IO.File]::ReadAllText($journal) | ConvertFrom-Json
    $state = if ($scenario -eq 'retry-cancelling') { 'cancelling' } else { 'running' }
    $identity = if ($scenario -eq 'retry-foreign') { 'foreign' } else { $token }
    if ($active.state -ne $state -or $active.render_transaction -ne $identity) { throw "$scenario changed journal" }
    foreach ($path in @($first, $second)) {
        $foreign = ($path -eq $first -and ($scenario -like '*-replaced' -or $scenario -eq 'existing')) -or
                   ($path -eq $second -and $scenario -eq 'collision')
        if ($foreign -ne [IO.File]::Exists($path) -or ($foreign -and [IO.File]::ReadAllText($path) -cne 'identical audio')) {
            throw "$scenario incorrect rollback of $path"
        }
    }
    if ((Test-Path -LiteralPath $audio) -or (Test-Path -LiteralPath "$output\.$token")) {
        throw "$scenario retained staging"
    }
    Write-Output "Passed $scenario"
}

$null = [IO.Directory]::CreateDirectory($root)
try {
    & $Lua -e "local f=assert(io.open(arg[2],'wb')); f:write(dofile(arg[1])); f:close(); os.exit()" -- - $module $worker
    if ($LASTEXITCODE) { throw 'Lua could not emit the publisher' }
    . $worker -Transaction $root
    foreach ($scenario in 'device','traversal','stream','expired','existing','collision','cancel',
                          'cancel-replaced','cancel-locked','retry-cancelling','retry-foreign','retry-replaced') {
        Test-PublicationRace $scenario
    }
} finally {
    [IO.Directory]::Delete($root, $true)
}
