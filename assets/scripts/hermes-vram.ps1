# Optional preload.json beside this script, e.g. {"mode":"manager"}.
# manager = warm Qwen only; both = also warm Gemma; demand = warm neither.
# Changes take effect on the next poll. A worker already running expires on
# its request's own keep_alive. Never evict it to apply a policy change.
function Get-HermesPreloadMode {
    param([string] $ConfigPath)
    if (!(Test-Path -LiteralPath $ConfigPath -PathType Leaf)) { return 'manager' }
    try {
        $config=Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 -ErrorAction Stop |
            ConvertFrom-Json -ErrorAction Stop
        if ($config.mode -is [string] -and $config.mode -in 'manager','both','demand') {
            return $config.mode
        }
    } catch { }
    # An invalid config cannot request additional allocations.
    return 'demand'
}

function Get-HermesModelAction {
    param(
        [bool] $OrcaOpen,
        [string] $Policy,
        [object[]] $Loaded,
        [datetimeoffset] $Now = [datetimeoffset]::Now
    )
    $manager='qwen3.5:9b-hermes-fast'
    $reviewer='gemma4:12b-worker-local'
    $managed=@($manager, $reviewer, 'qwen3.5:4b-worker-local')
    if (!$OrcaOpen) {
        foreach ($entry in $Loaded) {
            if ($entry.name -in $managed) {
                return @{model=$entry.name; stream=$false; keep_alive=0}
            }
        }
        return
    }
    if ($Policy -notin 'manager','both') { return }
    # Do not displace unrelated user workloads.
    if (@($Loaded | Where-Object { $_.name -notin $managed }).Count) { return }
    $targets=@($manager)
    if ($Policy -eq 'both') { $targets+=$reviewer }
    foreach ($model in $targets) {
        $entry=$Loaded | Where-Object name -eq $model
        if ($entry -and ([datetimeoffset]$entry.expires_at) -gt $Now.AddMinutes(3)) { continue }
        return @{model=$model; stream=$false; keep_alive='30m'}
    }
}

# Allow tests to import the policy without starting a monitor, WSL or Ollama.
if ($MyInvocation.InvocationName -eq '.') { return }

$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Net.Http
$handler=[Net.Http.HttpClientHandler]::new()
$handler.UseProxy=$false
$handler.AllowAutoRedirect=$false
$client=[Net.Http.HttpClient]::new($handler)
$client.BaseAddress=[uri]'http://127.0.0.1:11434/api/'
$client.Timeout=[TimeSpan]::FromSeconds(150)
$configPath=Join-Path $PSScriptRoot 'preload.json'
$orca=Join-Path $env:LOCALAPPDATA 'Programs\orca\Orca.exe'
$keepTask='HermesLocalWSLKeepAlive'
$nextPoll=[datetime]::MinValue
$previous=''
$pending=$null
$owned=$false
function Get-HermesMode {
    foreach ($proc in (Get-Process -Name Orca -ErrorAction SilentlyContinue)) {
        if ($proc.Path -eq $orca -and $proc.MainWindowHandle -ne 0) { return 'orca' }
    }
    return 'closed'
}
function Stop-HermesKeepAlive {
    if ((Get-ScheduledTask -TaskName $keepTask).State -eq 'Running') {
        Stop-ScheduledTask -TaskName $keepTask
    }
}
function Get-LoadedModels {
    $request=$client.GetStringAsync('ps')
    if (!$request.Wait(3000)) { throw 'Ollama timeout' }
    ($request.Result | ConvertFrom-Json).models
}
while ($true) {
    try {
        $state=Get-HermesMode
        $now=Get-Date
        if ($state -ne $previous) {
            $previous=$state
            $owned=$true
            $nextPoll=$now
        }
        $warm=$state -eq 'orca'
        if ($pending) {
            if (!$pending.IsCompleted) {
                if (!$warm -and $action.keep_alive -eq '30m') { $client.CancelPendingRequests() }
                continue
            }
            $content.Dispose()
            $task=$pending
            $pending=$null
            if (!$task.IsCanceled) {
                $response=$task.GetAwaiter().GetResult()
                try { $null=$response.EnsureSuccessStatusCode() } finally { $response.Dispose() }
            }
        }
        if ($now -lt $nextPoll -or ($state -eq 'closed' -and !$owned)) { continue }
        if ($warm) {
            $owned=$true
            if ((Get-ScheduledTask -TaskName $keepTask).State -ne 'Running') {
                Start-ScheduledTask -TaskName $keepTask
            }
        }
        $loaded=@(Get-LoadedModels)
        $nextPoll=$now.AddSeconds(10)
        $policy=Get-HermesPreloadMode -ConfigPath $configPath
        $action=Get-HermesModelAction -OrcaOpen $warm -Policy $policy -Loaded $loaded
        if (!$action) {
            if (!$warm) { Stop-HermesKeepAlive; $owned=$false }
            continue
        }
        # Empty prompt loads or releases the runner without generating text.
        $json=$action | ConvertTo-Json -Compress
        $content=[Net.Http.StringContent]::new($json,[Text.Encoding]::UTF8,'application/json')
        $pending=$client.PostAsync('generate',$content)
        $nextPoll=$now
    } catch {
        if ($state -eq 'closed') { Stop-HermesKeepAlive }
        $nextPoll=(Get-Date).AddSeconds(15)
    } finally {
        Start-Sleep -Seconds 3
    }
}
