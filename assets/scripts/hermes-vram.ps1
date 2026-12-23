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
    $managed=@($manager, $reviewer, 'qwen3.5:4b-worker-local', 'qwen2.5-coder:14b')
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
    if ($Policy -eq 'both' -and !($Loaded | Where-Object name -eq 'qwen2.5-coder:14b')) { $targets+=$reviewer }
    foreach ($model in $targets) {
        $entry=$Loaded | Where-Object name -eq $model
        if ($entry -and ([datetimeoffset]$entry.expires_at) -gt $Now.AddMinutes(3)) { continue }
        return @{model=$model; stream=$false; keep_alive='30m'}
    }
}

# Cold model loads must run inside WSL: a Windows client dropped during a long
# load makes Ollama abort the load and crash. Returns wsl.exe arguments, or
# nothing when the action is not a load or cannot be passed safely.
function Get-HermesWslLoadArgs {
    param([hashtable] $Action, [string] $PayloadPath)
    if ($Action.keep_alive -eq 0 -or $Action.model -notmatch '^[A-Za-z0-9._:-]+$') { return }
    if ($PayloadPath -notmatch '^([A-Za-z]):\\([^ "]+)$') { return }
    $linux='/mnt/'+$Matches[1].ToLower()+'/'+($Matches[2] -replace '\\','/')
    @('-d','Ubuntu-24.04','-u','ollama','--exec','curl','-sSf','-m','900','-o','/dev/null',
      '-H','Content-Type:application/json','--data-binary',"@$linux",'http://127.0.0.1:11434/api/generate')
}
# Pure retry policy: 15 s doubling per consecutive failure, capped at 300 s.
# Zero failures (after a success) means the base delay.
function Get-HermesRetryDelay {
    param([int] $Failures, [int] $BaseSeconds = 15, [int] $MaxSeconds = 300)
    if ($Failures -le 1) { return [Math]::Min($BaseSeconds, $MaxSeconds) }
    $exponent=[Math]::Min($Failures-1, 16)
    [int][Math]::Min([double]$BaseSeconds*[Math]::Pow(2,$exponent), [double]$MaxSeconds)
}
# Allow tests to import the policy without starting a monitor, WSL or Ollama.
# Missing or disabled task means the Orca guardian owns the keepalive: never throw.
function Get-HermesKeepAliveStep($State) {
    if (!$State -or $State -eq 'Disabled') { return 'skip' }
    if ($State -eq 'Running') { return 'running' }
    return 'start'
}
function Start-HermesKeepAlive {
    $task=Get-ScheduledTask -TaskName $keepTask -ErrorAction SilentlyContinue
    if ((Get-HermesKeepAliveStep $(if ($task) { [string]$task.State })) -eq 'start') {
        try { Start-ScheduledTask -TaskName $keepTask -ErrorAction Stop } catch {}
    }
}
function Stop-HermesKeepAlive {
    $task=Get-ScheduledTask -TaskName $keepTask -ErrorAction SilentlyContinue
    if ((Get-HermesKeepAliveStep $(if ($task) { [string]$task.State })) -eq 'running') {
        try { Stop-ScheduledTask -TaskName $keepTask -ErrorAction Stop } catch {}
    }
}
if ($MyInvocation.InvocationName -eq '.' -or $MyInvocation.ScriptName) { return }

$ErrorActionPreference='Stop'
# Logon task and manual startup can race. Keep one monitor; Windows releases
# this mutex automatically on clean exit or process failure.
$script:MonitorMutex=[Threading.Mutex]::new($false,'Local\HermesOrcaVramMonitor')
try { $script:MonitorOwnsMutex=$script:MonitorMutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $script:MonitorOwnsMutex=$true }
if (!$script:MonitorOwnsMutex) { exit 0 }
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
$dashboardPid=$null
$nextWslAttempt=[datetime]::MinValue
$failures=0
$nextPatchCheck=[datetime]::MinValue
$dashboardRoot='C:\Projects\orquestragem'
$dashboardPython=Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
$hermesRepo=Join-Path $env:LOCALAPPDATA 'hermes/hermes-agent'
$coderPatch=Join-Path $env:LOCALAPPDATA 'hermes/backups/coder-acp-1797659825/rota-coder.patch'
$gatePatch=Join-Path $env:LOCALAPPDATA 'hermes/backups/coder-acp-1797659825/rota-gate.patch'
function Get-HermesMode {
    foreach ($proc in (Get-Process -Name Orca -ErrorAction SilentlyContinue)) {
        if ($proc.Path -eq $orca -and $proc.MainWindowHandle -ne 0) { return 'orca' }
    }
    return 'closed'
}
function Ensure-HermesGateway {
    # Do not restart an existing gateway during ACP admission or startup.
    $existingGateway=Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'gateway (run|start)' -and $_.ExecutablePath -like '*hermes*' }
    if ($existingGateway) { return }
    $cli=Join-Path $env:LOCALAPPDATA 'hermes/bin/hermes.exe'
    if (!(Test-Path -LiteralPath $cli)) { throw 'Hermes CLI indisponível' }
    $result=& $cli gateway status 2>$null | Out-String
    if ($LASTEXITCODE -ne 0 -or $result -notmatch 'Gateway is running') {
        & $cli gateway ensure --timeout 60 2>&1 | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Hermes gateway não iniciou' }
    }
}
function Apply-HermesPatch {
    param([string] $Source,[string] $PatchPath,[string] $Marker)
    if ((Get-Content -LiteralPath $Source -Raw -Encoding UTF8).Contains($Marker)) { return }
    if ((Get-Date) -lt $nextPatchCheck) { throw 'Atualização Hermes requer revisão de compatibilidade' }
    if (!(Test-Path -LiteralPath $PatchPath)) { throw 'Backup de alteração Hermes ausente; arquivo atualizado preservado' }
    $git=Get-Command git.exe -ErrorAction SilentlyContinue
    if (!$git) { throw 'Git necessário para verificar a compatibilidade das alterações Hermes' }
    & $git.Source -C $hermesRepo apply --check $PatchPath 2>$null
    if ($LASTEXITCODE -ne 0) {
        $script:nextPatchCheck=(Get-Date).AddMinutes(2)
        throw 'Nova versão Hermes incompatível com o patch salvo; revisão manual necessária'
    }
    $backup=Join-Path (Join-Path $env:LOCALAPPDATA 'hermes/backups') ('pre-hermes-patch-'+(Get-Date -Format 'yyyyMMdd-HHmmss')+'.py')
    $before=(Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash
    Copy-Item -LiteralPath $source -Destination $backup
    if (!(Test-Path -LiteralPath $backup) -or (Get-FileHash -LiteralPath $backup -Algorithm SHA256).Hash -ne $before) {
        throw 'Backup da alteração Hermes não foi verificado; arquivo atualizado preservado'
    }
    & $git.Source -C $hermesRepo apply $PatchPath 2>$null
    if ($LASTEXITCODE -ne 0 -or !(Select-String -LiteralPath $source -SimpleMatch $Marker -Quiet)) {
        throw 'A alteração Hermes foi preservada em backup, mas precisa de revisão manual'
    }
}
function Ensure-HermesCoderPatch {
    if ($script:integrationNextCheck -and (Get-Date) -lt $script:integrationNextCheck) { return }
    $guard=Join-Path $env:LOCALAPPDATA 'hermes/tools/integration-preservation/preserve_hermes.py'
    if (!(Test-Path -LiteralPath $guard)) { throw 'Integration preservation bundle missing' }
    $result=& $dashboardPython -I -B $guard --home (Join-Path $env:LOCALAPPDATA 'hermes')
    if ($LASTEXITCODE -ne 0) { throw 'Integration compatibility check blocked; see state/integration-preservation.json' }
    $state=$result | ConvertFrom-Json
    if ($state.state -eq 'restored') { $script:integrationRestartPending=$true }
    if ($script:integrationRestartPending) {
        $cli=Join-Path $env:LOCALAPPDATA 'hermes/bin/hermes.exe'
        # No force or yes flags: active work must not be interrupted.
        $null=& $cli gateway restart --detach 2>&1
        if ($LASTEXITCODE -ne 0) { throw 'Integration restored; safe gateway restart pending' }
        $script:integrationRestartPending=$false
    }
    $script:integrationNextCheck=(Get-Date).AddSeconds(30)
}
function Ensure-LocalOllama {
    try {
        $probe=$client.GetStringAsync('tags')
        if ($probe.Wait(2500) -and $probe.Result) { return }
    } catch { }
    if ((Get-Date) -lt $nextWslAttempt) { return }
    $script:nextWslAttempt=(Get-Date).AddSeconds(45)
    $wsl=Join-Path $env:WINDIR 'System32\wsl.exe'
    $p=Start-Process -FilePath $wsl -ArgumentList @('-d','Ubuntu-24.04','-u','root','--','systemctl','start','ollama') -WindowStyle Hidden -PassThru
    if (!$p.WaitForExit(30000) -or $p.ExitCode -ne 0) { throw 'Ollama local não iniciou no WSL' }
    $probe=$client.GetStringAsync('tags')
    if (!$probe.Wait(5000) -or !$probe.Result) { throw 'API Ollama local indisponível' }
}
function Ensure-LocalDashboard {
    $listener=Get-NetTCPConnection -State Listen -LocalPort 8765 -ErrorAction SilentlyContinue
    if ($listener) {
        foreach ($entry in $listener) {
            $existing=Get-CimInstance Win32_Process -Filter "ProcessId=$($entry.OwningProcess)" -ErrorAction SilentlyContinue
            if ($existing -and $existing.Name -eq 'python.exe' -and
                $existing.CommandLine -match 'dashboard[\\/]painel_local\.py') {
                $script:dashboardPid=$existing.ProcessId
                return
            }
        }
        return
    }
    if (!(Test-Path -LiteralPath $dashboardPython) -or !(Test-Path -LiteralPath (Join-Path $dashboardRoot 'dashboard/painel_local.py'))) {
        throw 'Dashboard local indisponível'
    }
    $p=Start-Process -FilePath $dashboardPython -ArgumentList @('-I','-B','dashboard/painel_local.py') `
        -WorkingDirectory $dashboardRoot -WindowStyle Hidden -PassThru
    $script:dashboardPid=$p.Id
}
function Stop-LocalDashboard {
    if (!$dashboardPid) { return }
    $proc=Get-CimInstance Win32_Process -Filter "ProcessId=$dashboardPid" -ErrorAction SilentlyContinue
    if ($proc -and $proc.Name -eq 'python.exe' -and $proc.CommandLine -like '*dashboard/painel_local.py*') {
        Stop-Process -Id $dashboardPid -Force -ErrorAction SilentlyContinue
    }
    $script:dashboardPid=$null
}
function Stop-LocalOllama {
    $wsl=Join-Path $env:WINDIR 'System32\wsl.exe'
    if (Test-Path -LiteralPath $wsl) {
        $p=Start-Process -FilePath $wsl -ArgumentList @('-d','Ubuntu-24.04','-u','root','--','systemctl','stop','ollama') -WindowStyle Hidden -PassThru
        if (!$p.WaitForExit(15000)) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue }
    }
}
function Stop-HermesGateway {
    $cli=Join-Path $env:LOCALAPPDATA 'hermes/bin/hermes.exe'
    if (Test-Path -LiteralPath $cli) {
        # No --yes: the CLI refuses to interrupt active turns without consent.
        try { $null=& $cli gateway stop 2>$null } catch {}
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
        if ($state -ne $previous -or ($state -eq 'orca' -and $now -ge $nextPoll)) {
            $previous=$state
            $owned=$true
            $nextPoll=$now
        }
        $warm=$state -eq 'orca'
        if ($warm -and $now -ge $nextPoll) {
            Ensure-LocalOllama
            Ensure-HermesCoderPatch
            Ensure-HermesGateway
            Ensure-LocalDashboard
        }
        if ($pending) {
            if ($pending -is [Diagnostics.Process]) {
                # Never abort a load in flight: let it finish, then policy unloads it.
                # Only a wedged wsl.exe is killed; a normal load is never cancelled.
                if (!$pending.HasExited -and ([datetime]::UtcNow - $pendingStarted).TotalMinutes -gt 20) { $pending.Kill() }
                if (!$pending.HasExited) { continue }
                $code=$pending.ExitCode
                $pending.Dispose()
                $pending=$null
                Remove-Item -LiteralPath $payload -Force -ErrorAction SilentlyContinue
                if ($code -ne 0) { throw "Carga do modelo falhou no WSL (curl $code)" }
                $failures=0
            } else {
                if (!$pending.IsCompleted) { continue }
                $content.Dispose()
                $task=$pending
                $pending=$null
                if (!$task.IsCanceled) {
                    $response=$task.GetAwaiter().GetResult()
                    try { $null=$response.EnsureSuccessStatusCode() } finally { $response.Dispose() }
                }
                $failures=0
            }
        }
        if (($now -lt $nextPoll -and !($warm -and (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'coder-finished.stamp')))) -or ($state -eq 'closed' -and !$owned)) { continue }
        if ($warm) {
            $owned=$true
            Start-HermesKeepAlive
        }
        $loaded=@(Get-LoadedModels)
        # Consume completion only after Ollama confirms the reviewer is resident.
        $startPath=Join-Path $PSScriptRoot 'coder-started.stamp'
        $endPath=Join-Path $PSScriptRoot 'coder-finished.stamp'
        $started=Get-Item -LiteralPath $startPath -ErrorAction SilentlyContinue
        $ended=Get-Item -LiteralPath $endPath -ErrorAction SilentlyContinue
        if ($warm -and $ended -and (!$started -or $ended.LastWriteTimeUtc -ge $started.LastWriteTimeUtc) -and
            !($loaded | Where-Object name -eq 'qwen2.5-coder:14b')) {
            if ($started -and [IO.File]::GetLastWriteTimeUtc($startPath) -eq $started.LastWriteTimeUtc) {
                Remove-Item -LiteralPath $startPath -Force
            }
            if (($loaded | Where-Object name -eq 'gemma4:12b-worker-local') -and
                [IO.File]::GetLastWriteTimeUtc($endPath) -eq $ended.LastWriteTimeUtc) {
                Remove-Item -LiteralPath $endPath -Force
            }
        }
        $nextPoll=$now.AddSeconds(10)
        $policy=Get-HermesPreloadMode -ConfigPath $configPath
        # A loading Coder is missing from Ollama /api/ps until GPU allocation finishes.
        if ($warm -and $policy -eq 'both') {
            $stamp=Get-Item -LiteralPath (Join-Path $PSScriptRoot 'coder-started.stamp') -ErrorAction SilentlyContinue
            if ($stamp -and $stamp.LastWriteTimeUtc -gt [datetime]::UtcNow.AddSeconds(-120)) { $policy='manager' }
        }
        # Warm reclaimable Linux page cache once per reviewer residency.
        # No inference, GPU allocation or additional copy on disk.
        $reviewReady=$warm -and $policy -eq 'both' -and ($loaded | Where-Object name -eq 'gemma4:12b-worker-local') -and !($loaded | Where-Object name -eq 'qwen2.5-coder:14b')
        if (!$reviewReady) { $prefetched=$false }
        if ($reviewReady -and !$prefetched -and (!$prefetchProc -or $prefetchProc.HasExited)) {
            $prefetched=$true
            $wslExe=Join-Path $env:WINDIR 'System32\wsl.exe'
            $modelRoot='/usr/share/ollama/.ollama/models'
            $manifest=& $wslExe -d Ubuntu-24.04 -u ollama --exec cat "$modelRoot/manifests/registry.ollama.ai/library/qwen2.5-coder/14b" 2>$null | ConvertFrom-Json
            $layer=$manifest.layers | Where-Object mediaType -eq 'application/vnd.ollama.image.model' | Select-Object -First 1
            $available=& $wslExe -d Ubuntu-24.04 -u ollama --exec grep '^MemAvailable:' /proc/meminfo
            $blocks=0
            if ($available -match '^MemAvailable:\s+(\d+)') {
                $blocks=[math]::Floor(([long]$Matches[1]*1024-1GB)/4MB)
            }
            if ($blocks -ge 256 -and $layer.digest -cmatch '^sha256:[a-f0-9]{64}$') {
                $blob=$layer.digest.Replace(':','-')
                $prefetchProc=Start-Process -FilePath $wslExe -WindowStyle Hidden -PassThru -ArgumentList @('-d','Ubuntu-24.04','-u','ollama','--exec','ionice','-c','3','dd',"if=$modelRoot/blobs/$blob",'of=/dev/null','bs=4M',"count=$blocks",'status=none')
            }
        }
        $action=Get-HermesModelAction -OrcaOpen $warm -Policy $policy -Loaded $loaded
        if (!$action) {
            $failures=0
            if (!$warm) {
                Stop-HermesKeepAlive
                if (@($loaded).Count -eq 0) { Stop-LocalOllama }
                Stop-LocalDashboard
                Stop-HermesGateway
                $owned=$false
            }
            continue
        }
        # Empty prompt loads or releases the runner without generating text.
        $json=$action | ConvertTo-Json -Compress
        $payload=Join-Path $PSScriptRoot 'hermes-vram-load.json'
        $wslArgs=Get-HermesWslLoadArgs -Action $action -PayloadPath $payload
        if (!$wslArgs -and $action.keep_alive -ne 0) { throw 'Carga a frio recusada: caminho ou modelo nao pode ir pelo WSL' }
        if ($wslArgs) {
            [IO.File]::WriteAllText($payload,$json,[Text.UTF8Encoding]::new($false))
            $pending=Start-Process -FilePath (Join-Path $env:WINDIR 'System32\wsl.exe') -ArgumentList $wslArgs -WindowStyle Hidden -PassThru
            $pendingStarted=[datetime]::UtcNow
        } else {
            $content=[Net.Http.StringContent]::new($json,[Text.Encoding]::UTF8,'application/json')
            $pending=$client.PostAsync('generate',$content)
        }
        $nextPoll=$now
    } catch {
        # Cleanup is best-effort: at boot WSL/Ollama/Hermes may not be ready, and a
        # throw here under ErrorActionPreference=Stop would end the monitor (exit 1)
        # instead of falling through to the retry backoff below.
        if ($state -eq 'closed') {
            try { Stop-HermesKeepAlive } catch {}
            try { Stop-LocalDashboard } catch {}
            try { Stop-HermesGateway } catch {}
            $owned=$false
        }
        $failures++
        $nextPoll=(Get-Date).AddSeconds((Get-HermesRetryDelay -Failures $failures))
    } finally {
        Start-Sleep -Seconds 3
    }
}
