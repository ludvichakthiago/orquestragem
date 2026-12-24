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
# Factory guard: an empty /api/ps does not mean an idle GPU.
$warmAction=@{model=$manager;stream=$false;keep_alive='30m'}
$unloadAction=@{model='qwen2.5-coder:14b';stream=$false;keep_alive=0}
$baton=[pscustomobject]@{holder='attempt-1';model='qwen2.5-coder:14b';live=1}
$liveOnly=[pscustomobject]@{holder=$null;model=$null;live=2}
$idle=[pscustomobject]@{holder=$null;model=$null;live=0}
$need=7.6GB
function Assert-Block($expected,[hashtable]$p) {
    $got=Get-HermesBlockReason @p
    if ("$got" -ne "$expected") { throw "Block reason: expected '$expected', got '$got' for $($p | ConvertTo-Json -Compress -Depth 3)" }
    $script:cases++
}
Assert-Block 'baton' @{Action=$warmAction;Factory=$baton;Loaded=@()}
Assert-Block 'baton' @{Action=$unloadAction;Factory=$baton;Loaded=@($coder)}
Assert-Block 'baton' @{Action=$null;Factory=$baton;Loaded=@()}
Assert-Block 'attempt' @{Action=$warmAction;Factory=$liveOnly;Loaded=@()}
Assert-Block 'attempt' @{Action=$unloadAction;Factory=$liveOnly;Loaded=@($coder)}
Assert-Block 'cli' @{Action=$warmAction;Factory=$idle;CliModels=@('qwen3.8:27b');Loaded=@()}
Assert-Block $null @{Action=$unloadAction;Factory=$idle;CliModels=@('qwen3.8:27b');Loaded=@($coder)}
Assert-Block 'vram' @{Action=$warmAction;Factory=$idle;Loaded=@();UsedMiB=18000;TotalMiB=24576;NeedBytes=$need}
Assert-Block $null @{Action=$warmAction;Factory=$idle;Loaded=@();UsedMiB=10500;TotalMiB=24576;NeedBytes=$need}
Assert-Block $null @{Action=$warmAction;Factory=$idle;Loaded=@($expiring);UsedMiB=23000;TotalMiB=24576;NeedBytes=$need}
Assert-Block $null @{Action=$warmAction;Factory=$null;Loaded=@()}
Assert-Block $null @{Action=$warmAction;Factory=$idle;CliModels=@();Loaded=@()}
$cliLines=@(
    'C:\x\hermes.exe chat -m qwen3.8:27b -q hi',
    '"C:\py\python.exe" -I "C:\x\hermes.exe" --model=qwen2.5-coder:14b chat',
    'C:\py\python.exe -m hermes_cli.main --profile default gateway run --quiet',
    'C:\x\hermes.exe -m qwen3.5:9b-hermes-fast chat',
    'C:\x\hermes.exe -z prompt',
    'git.exe -C C:\x\hermes-agent commit -m msg',
    'C:\x\hermes.exe chat --model "gemma4:12b"',
    'C:\py\python.exe C:\other\tool.py -m qwen3.8:27b',
    $null)
$cliModels=@(Get-HermesCliModels -CommandLines $cliLines)
if (($cliModels -join ',') -ne 'qwen3.8:27b,qwen2.5-coder:14b,gemma4:12b') { throw "CLI models: $($cliModels -join ',')" }
$script:cases++
if (@(Get-HermesCliModels -CommandLines @()).Count) { throw 'No CLI lines means no models' }
$script:cases++
$smi=ConvertFrom-HermesNvidiaSmi -Lines @('17870, 24576')
if ($smi.Count -ne 2 -or $smi[0] -ne 17870 -or $smi[1] -ne 24576) { throw 'nvidia-smi parse' }
if (ConvertFrom-HermesNvidiaSmi -Lines @('NVIDIA-SMI has failed')) { throw 'nvidia-smi failure must yield nothing' }
$script:cases+=2
if ((Get-HermesModelNeedBytes -Model $manager -Tags @(@{name=$manager;size=6550825595})) -ne (6550825595+1GB)) { throw 'Need from tags' }
if ((Get-HermesModelNeedBytes -Model $manager -Tags $null) -ne 9GB) { throw 'Need fallback' }
$script:cases+=2
# Real read-only query against a temporary engine database.
$py=Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
if (!(Test-Path -LiteralPath $py)) { $py=(Get-Command python.exe -ErrorAction SilentlyContinue).Source }
if ($null -ne (Get-HermesFactoryState -DbPath (Join-Path $env:TEMP 'missing-hermes-vram.sqlite') -Python $py)) { throw 'Missing DB must not block' }
$script:cases++
if ($py) {
    $dbDir=Join-Path $env:TEMP ('hermes-vram-test-'+[guid]::NewGuid().ToString('N'))
    $null=New-Item -ItemType Directory -Path $dbDir
    try {
        $db=Join-Path $dbDir 'engine.sqlite'
        $seed=@'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('CREATE TABLE gpu_owner(id INTEGER PRIMARY KEY CHECK(id=1), holder TEXT, model TEXT, token INTEGER NOT NULL, acquired_at TEXT)')
db.execute('CREATE TABLE contract_objects(id TEXT PRIMARY KEY, kind TEXT NOT NULL, project TEXT NOT NULL, revision INTEGER, data TEXT NOT NULL)')
db.execute('INSERT INTO gpu_owner VALUES(1, ?, ?, 3, ?)', (None if sys.argv[2] == '-' else sys.argv[2], None if sys.argv[3] == '-' else sys.argv[3], '2026-12-24'))
for i, state in enumerate(sys.argv[4].split(',') if sys.argv[4] else []):
    db.execute('INSERT INTO contract_objects VALUES(?, ?, ?, 1, ?)', ('a%d' % i, 'Attempt', 'p', '{"state": "%s"}' % state))
db.execute('INSERT INTO contract_objects VALUES(?, ?, ?, 1, ?)', ('t', 'Task', 'p', '{"state": "running"}'))
db.commit()
db.close()
'@
        $seed | & $py -I -B - $db 'attempt-9' 'qwen2.5-coder:14b' 'running,validated,cancelled'
        $state=Get-HermesFactoryState -DbPath $db -Python $py
        if ($state.holder -ne 'attempt-9' -or $state.model -ne 'qwen2.5-coder:14b' -or $state.live -ne 1) { throw "Factory state: $($state | ConvertTo-Json -Compress)" }
        Remove-Item -LiteralPath $db
        $seed | & $py -I -B - $db '-' '-' 'prepared,dispatched,failed'
        $state=Get-HermesFactoryState -DbPath $db -Python $py
        if ($state.holder -or $state.live -ne 2) { throw "Factory live attempts: $($state | ConvertTo-Json -Compress)" }
        Remove-Item -LiteralPath $db
        $seed | & $py -I -B - $db '-' '-' 'validated'
        if ((Get-HermesBlockReason -Action $warmAction -Factory (Get-HermesFactoryState -DbPath $db -Python $py) -Loaded @())) { throw 'Idle factory must not block' }
        [IO.File]::WriteAllText($db,'not a database')
        $state=Get-HermesFactoryState -DbPath $db -Python $py
        if ($state.holder -or [int]$state.live) { throw 'Corrupt DB must not block' }
        $script:cases+=4
    } finally {
        Remove-Item -LiteralPath $dbDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
# Guard wiring with mocked probes; a failing probe never throws out of the loop.
$script:mockFactory=$idle; $script:mockLines=@(); $script:mockGpu=@(10500,24576)
function Get-HermesFactoryState { $script:mockFactory }
function Get-HermesCliCommandLines { $script:mockLines }
function Get-HermesGpuMemory { $script:mockGpu }
function Get-HermesModelTags { @(@{name=$manager;size=6550825595}) }
# A settled memory: one prior empty sample 10 s ago at the current VRAM, no foreign model.
function New-SettledMemory {
    $used=if (@($script:mockGpu).Count -eq 2) { [double]$script:mockGpu[0] } else { -1 }
    @{ForeignAt=$null; ForeignModel=$null; EmptyAt=$now.AddSeconds(-10); EmptyUsedMiB=$used; LoadAt=$null}
}
function Assert-Guard($expected,$action,$loaded) {
    $got=Get-HermesGuardReason -Action $action -Loaded $loaded -Memory (New-SettledMemory) -Now $now
    if ("$got" -ne "$expected") { throw "Guard: expected '$expected', got '$got'" }
    $script:cases++
}
Assert-Guard $null $warmAction @()
$script:mockFactory=$baton
Assert-Guard 'baton' $warmAction @()
Assert-Guard 'baton' $unloadAction @($coder)
Assert-Guard 'baton' $null @()
$script:mockFactory=$liveOnly
Assert-Guard 'attempt' $warmAction @()
$script:mockFactory=$idle; $script:mockLines=@('C:\x\hermes.exe chat -m qwen3.8:27b')
Assert-Guard 'cli' $warmAction @()
Assert-Guard 'cli' $null @()
Assert-Guard $null $unloadAction @($coder)
$script:mockLines=@(); $script:mockGpu=@(18000,24576)
Assert-Guard 'vram' $warmAction @()
Assert-Guard $null @{model=$gemma;stream=$false;keep_alive='30m'} @($ready)
$script:mockGpu=$null
Assert-Guard $null $warmAction @()
# Replay of the 24/12 oscillation: 27b gestor idle, expires, reloads while /api/ps is empty.
$big=@{name='qwen3.8:27b';expires_at=$now.AddMinutes(5).ToString('o')}
$mem=@{ForeignAt=$null; ForeignModel=$null; EmptyAt=$null; EmptyUsedMiB=-1; LoadAt=$null}
function Step-Guard($expected,$loaded,$gpu,$at,$action=$warmAction) {
    $script:mockGpu=$gpu
    Update-HermesGuardMemory -Memory $mem -Loaded $loaded -Now $at
    $got=Get-HermesGuardReason -Action $action -Loaded $loaded -Memory $mem -Now $at
    if ("$got" -ne "$expected") { throw "Replay at +$(($at-$now).TotalSeconds)s: expected '$expected', got '$got'" }
    $script:cases++
}
$script:mockFactory=$idle; $script:mockLines=@()
Update-HermesGuardMemory -Memory $mem -Loaded @($big) -Now $now
if ($mem.ForeignModel -ne 'qwen3.8:27b' -or $mem.ForeignAt -ne $now) { throw 'Foreign model must be remembered' }
$script:cases++
# (a) 27b expired 5 min ago: /api/ps empty, VRAM free, still no warm.
Step-Guard 'recent' @() @(1500,24576) $now.AddMinutes(5)
Step-Guard 'recent' @() @(1500,24576) $now.AddMinutes(9.9)
# Unloads are never held by the memory.
Step-Guard $null @() @(1500,24576) $now.AddMinutes(5) $unloadAction
# After the hold: first empty sample settles, the next one without growth warms.
Step-Guard 'settle' @() @(1500,24576) $now.AddMinutes(11)
Step-Guard $null @() @(1500,24576) $now.AddMinutes(11).AddSeconds(10)
# (b) A load elsewhere: VRAM grows with /api/ps empty, then plateaus; held 120 s, never extended.
$t=$now.AddMinutes(20)
Step-Guard 'settle' @() @(1500,24576) $t
Step-Guard 'loading' @() @(4500,24576) $t.AddSeconds(10)
Step-Guard 'loading' @() @(4600,24576) $t.AddSeconds(70)
Step-Guard $null @() @(4600,24576) $t.AddSeconds(130)
# A stale sample (monitor paused) must settle again, not compare across a gap.
Step-Guard 'settle' @() @(4600,24576) $t.AddSeconds(240)
# A non-empty /api/ps drops the sample; managed models do not refresh the foreign memory.
Update-HermesGuardMemory -Memory $mem -Loaded @($ready) -Now $t.AddSeconds(250)
if ($mem.EmptyAt -or $mem.ForeignAt -ne $now) { throw 'Managed model must clear sample and keep ForeignAt' }
$script:cases++
# nvidia-smi missing: no sample, no settle block (only recent still applies).
$mem.ForeignAt=$null
Step-Guard $null @() $null $t.AddSeconds(260)
# (c) baton and attempt still win over the memory.
$mem.ForeignAt=$t.AddSeconds(260)
$script:mockFactory=$baton
Step-Guard 'baton' @() @(1500,24576) $t.AddSeconds(270)
$script:mockFactory=$liveOnly
Step-Guard 'attempt' @() @(1500,24576) $t.AddSeconds(280)
# (d) a Hermes CLI on the 27b blocks even with no memory at all.
$script:mockFactory=$idle; $script:mockLines=@('C:\x\hermes.exe chat -m qwen3.8:27b')
$mem.ForeignAt=$null
Step-Guard 'cli' @() @(1500,24576) $t.AddSeconds(290)
$script:mockLines=@()
# Pure decision: recent also holds a second warm target while the manager is resident.
Assert-Block 'recent' @{Action=@{model=$gemma;stream=$false;keep_alive='30m'};Factory=$idle;Loaded=@($ready);Memory=@{ForeignAt=$now.AddMinutes(-3)};Now=$now}
Assert-Block $null @{Action=$warmAction;Factory=$idle;Loaded=@();UsedMiB=1500;TotalMiB=24576;NeedBytes=$need;Memory=@{ForeignAt=$now.AddMinutes(-11);EmptyAt=$now.AddSeconds(-10);EmptyUsedMiB=1500};Now=$now}
Assert-Block 'loading' @{Action=$warmAction;Factory=$idle;Loaded=@();UsedMiB=2100;TotalMiB=24576;NeedBytes=$need;Memory=@{EmptyAt=$now.AddSeconds(-10);EmptyUsedMiB=1500};Now=$now}
Assert-Block $null @{Action=$warmAction;Factory=$idle;Loaded=@();UsedMiB=1900;TotalMiB=24576;NeedBytes=$need;Memory=@{EmptyAt=$now.AddSeconds(-10);EmptyUsedMiB=1500};Now=$now}
Assert-Block 'vram' @{Action=$warmAction;Factory=$idle;Loaded=@();UsedMiB=18000;TotalMiB=24576;NeedBytes=$need;Memory=@{};Now=$now}
$script:mockGpu=@(10500,24576)
function Get-HermesFactoryState { throw 'db locked' }
function Get-HermesCliCommandLines { throw 'CIM unavailable' }
function Get-HermesGpuMemory { throw 'nvidia-smi missing' }
function Get-HermesModelTags { throw 'Ollama down' }
Assert-Guard $null $warmAction @()
Assert-Guard $null $null @()
# The loop consults the guard before any warm, unload or closed-state cleanup.
$source=Get-Content -LiteralPath (Join-Path $PSScriptRoot '../assets/scripts/hermes-vram.ps1') -Raw
$actionAt=$source.IndexOf('$action=Get-HermesModelAction -OrcaOpen')
$guardAt=$source.IndexOf('Get-HermesGuardReason -Action $action -Loaded $loaded')
$cleanupAt=$source.IndexOf('Stop-LocalOllama }', $actionAt)
$loadAt=$source.IndexOf('$wslArgs=Get-HermesWslLoadArgs -Action $action')
if ($actionAt -lt 0 -or $guardAt -lt $actionAt -or $cleanupAt -lt $guardAt -or $loadAt -lt $guardAt) { throw 'Guard must run before warm, unload and cleanup' }
$script:cases++
# The memory sees every poll's /api/ps, before the action is chosen.
$psAt=$source.IndexOf('$loaded=@(Get-LoadedModels)')
$memAt=$source.IndexOf('Update-HermesGuardMemory -Memory $script:HermesGuardMemory -Loaded $loaded')
if ($psAt -lt 0 -or $memAt -lt $psAt -or $memAt -gt $actionAt) { throw 'Memory must be updated every poll before the action' }
$script:cases++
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
