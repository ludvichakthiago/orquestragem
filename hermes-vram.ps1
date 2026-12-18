$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Net.Http
$handler=[Net.Http.HttpClientHandler]::new()
$handler.UseProxy=$false
$handler.AllowAutoRedirect=$false
$client=[Net.Http.HttpClient]::new($handler)
$client.BaseAddress=[uri]'http://127.0.0.1:11434/api/'
$client.Timeout=[TimeSpan]::FromSeconds(150)
$models=@('qwen3.5:9b-hermes-fast','gemma4:12b-worker-local')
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
                if (!$warm -and $ttl -eq '30m') { $client.CancelPendingRequests() }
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
        $active=@($loaded | Where-Object { $_.name -in $models })
        if (!$warm -and !$active.Count) { Stop-HermesKeepAlive; $owned=$false; continue }
        if ($warm -and @($loaded | Where-Object { $_.name -notin $models }).Count) { continue }
        foreach ($model in $models) {
            $entry=$active | Where-Object name -eq $model
            if ($warm) {
                if ($entry -and ([datetimeoffset]$entry.expires_at) -gt [datetimeoffset]::Now.AddMinutes(3)) { continue }
                $ttl='30m'
                $owned=$true
            } else {
                if (!$entry) { continue }
                $ttl=0
            }
            # Empty prompt loads or releases the runner without generating text.
            $json=@{model=$model;stream=$false;keep_alive=$ttl} | ConvertTo-Json -Compress
            $content=[Net.Http.StringContent]::new($json,[Text.Encoding]::UTF8,'application/json')
            $pending=$client.PostAsync('generate',$content)
            $nextPoll=$now
            break
        }
    } catch {
        if ($state -eq 'closed') { Stop-HermesKeepAlive }
        $nextPoll=(Get-Date).AddSeconds(15)
    } finally {
        Start-Sleep -Seconds 3
    }
}
