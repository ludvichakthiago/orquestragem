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
$coder=@{name='qwen2.5-coder:14b';expires_at=$now.AddMinutes(5).ToString('o')}
Assert-HermesAction $true both @($ready,$coder) $null
Assert-HermesAction $false manager @($coder) $coder.name 0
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
$loadArgs=Get-HermesWslLoadArgs -Action @{model=$manager;stream=$false;keep_alive='30m'} -PayloadPath 'C:\Users\x\AppData\Local\Temp\hermes-vram-load.json'
if (!$loadArgs -or $loadArgs -notcontains 'curl' -or $loadArgs -notcontains '@/mnt/c/Users/x/AppData/Local/Temp/hermes-vram-load.json' -or $loadArgs -notcontains '-m') { throw 'Load must run through curl inside WSL' }
$script:cases++
foreach ($case in @(
    @{a=@{model=$manager;keep_alive=0};p='C:\t\x.json'},
    @{a=@{model='bad name";x';keep_alive='30m'};p='C:\t\x.json'},
    @{a=@{model=$manager;keep_alive='30m'};p='C:\with space\x.json'},
    @{a=@{model=$manager;keep_alive='30m'};p='\\server\share\x.json'})) {
    if (Get-HermesWslLoadArgs -Action $case.a -PayloadPath $case.p) { throw "Unsafe or unload action must not use WSL load: $($case.a.model) $($case.p)" }
    $script:cases++
}
$expectedDelays=@{0=15;1=15;2=30;3=60;4=120;5=240;6=300;7=300;50=300;1000=300}
foreach ($key in $expectedDelays.Keys) {
    $got=Get-HermesRetryDelay -Failures $key
    if ($got -ne $expectedDelays[$key]) { throw "Retry delay for $key failures: expected $($expectedDelays[$key]), got $got" }
    $script:cases++
}
if ((Get-HermesRetryDelay -Failures -3) -ne 15) { throw 'Negative failures must use base delay' }
$script:cases++
if ((Get-HermesRetryDelay -Failures 2 -BaseSeconds 10 -MaxSeconds 25) -ne 20 -or (Get-HermesRetryDelay -Failures 3 -BaseSeconds 10 -MaxSeconds 25) -ne 25) { throw 'Custom base/cap' }
$script:cases++
# Reset after success: the delay returns to the base value.
if ((Get-HermesRetryDelay -Failures 0) -ge (Get-HermesRetryDelay -Failures 4)) { throw 'Reset must restore base delay' }
$script:cases++
# Keepalive: disabled or missing task belongs to the Orca guardian and never throws.
foreach ($c in @(@($null,'skip'),@('Disabled','skip'),@('Running','running'),@('Ready','start'))) {
    if ((Get-HermesKeepAliveStep $c[0]) -ne $c[1]) { throw "KeepAlive step for $($c[0])" }
    $script:cases++
}
function Get-ScheduledTask { [pscustomobject]@{ State='Disabled' } }
function Start-ScheduledTask { throw 'must not start a disabled task' }
function Stop-ScheduledTask { throw 'must not stop a disabled task' }
Start-HermesKeepAlive; Stop-HermesKeepAlive
function Get-ScheduledTask { $null }
Start-HermesKeepAlive; Stop-HermesKeepAlive
function Get-ScheduledTask { [pscustomobject]@{ State='Ready' } }
function Start-ScheduledTask { throw 'Access denied' }
Start-HermesKeepAlive
$script:cases+=3
Write-Output "$cases policy checks passed"
