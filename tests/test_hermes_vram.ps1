$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot '../assets/scripts/hermes-vram.ps1')
$now=[datetimeoffset]'2026-12-18T17:25:00-03:00'
$manager='qwen3.5:9b-hermes-fast'
$gemma='gemma4:12b-worker-local'
$small='qwen3.5:4b-worker-local'
$ready=@{name=$manager;expires_at=$now.AddMinutes(15).ToString('o')}
$reviewer=@{name=$gemma;expires_at=$now.AddMinutes(1).ToString('o')}
$worker=@{name=$small;expires_at=$now.AddMinutes(1).ToString('o')}
$foreign=@{name='another-model';expires_at=$now.AddMinutes(30).ToString('o')}
$expiring=@{name=$manager;expires_at=$now.AddMinutes(2).ToString('o')}
$script:cases=0
function Assert-HermesAction($open,$policy,$loaded,$model,$ttl) {
    $action=Get-HermesModelAction -OrcaOpen $open -Policy $policy -Loaded $loaded -Now $now
    if ($null -eq $model) {
        if ($action) { throw "Unexpected action: $($action | ConvertTo-Json -Compress)" }
    } elseif (!$action -or $action.model -ne $model -or $action.keep_alive -ne $ttl -or $action.stream) {
        throw "Expected $model $ttl, got $($action | ConvertTo-Json -Compress)"
    }
    $script:cases++
}
Assert-HermesAction $true manager @() $manager '30m'
Assert-HermesAction $true manager @($ready) $null
Assert-HermesAction $true manager @($expiring) $manager '30m'
Assert-HermesAction $true manager @($ready,$reviewer,$worker) $null
Assert-HermesAction $true manager @($reviewer) $manager '30m'
Assert-HermesAction $true both @($ready) $gemma '30m'
Assert-HermesAction $true both @($ready,$reviewer) $gemma '30m'
Assert-HermesAction $true both @($foreign) $null
Assert-HermesAction $true demand @() $null
Assert-HermesAction $true demand @($expiring,$reviewer) $null
Assert-HermesAction $false manager @($ready) $manager 0
Assert-HermesAction $false demand @($reviewer) $gemma 0
Assert-HermesAction $false manager @($worker) $small 0
Assert-HermesAction $false both @($foreign) $null
Assert-HermesAction $false demand @() $null
$temp=[IO.Path]::GetTempFileName()
try {
    foreach ($mode in 'manager','both','demand','bad') {
        [IO.File]::WriteAllText($temp,(@{mode=$mode} | ConvertTo-Json))
        $expected=if ($mode -eq 'bad') { 'demand' } else { $mode }
        if ((Get-HermesPreloadMode $temp) -ne $expected) { throw "Config: $mode" }
        $script:cases++
    }
    [IO.File]::WriteAllText($temp,'{bad')
    if ((Get-HermesPreloadMode $temp) -ne 'demand') { throw 'Invalid JSON' }
    $script:cases++
} finally {
    Remove-Item -LiteralPath $temp
}
if ((Get-HermesPreloadMode $temp) -ne 'manager') { throw 'Missing file' }
$script:cases++
Write-Output "$cases policy checks passed"
