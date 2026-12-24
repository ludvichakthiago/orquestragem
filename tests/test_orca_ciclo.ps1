$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '../scripts/orca_ciclo.ps1')
$t0 = [datetime]'2026-12-23T10:00:00'
$script:n = 0
function Assert-Acao($esperada, $aberto, $desde, $agora, $pids, $motor, $ativo = $false) {
    $r = Get-CicloAcao -OrcaAberto $aberto -FechadoDesde $desde -Agora $agora -DebounceSegundos 20 -Pids $pids -TarefaMotorRodando $motor -Ativo $ativo
    if ($r.acao -ne $esperada) { throw "Esperado $esperada, veio $($r.acao) ($($r.motivo))" }
    $script:n++
}
Assert-Acao 'Subir' $true $null $t0 @() $false
Assert-Acao 'Nada' $true $null $t0 @(10) $false
Assert-Acao 'Nada' $false $null $t0 @() $false
Assert-Acao 'AguardarDebounce' $false $null $t0 @(10) $false
Assert-Acao 'AguardarDebounce' $false $t0 $t0.AddSeconds(19) @(10) $false
Assert-Acao 'Parar' $false $t0 $t0.AddSeconds(20) @(10) $false
Assert-Acao 'AdiarTarefaMotor' $false $t0 $t0.AddSeconds(60) @(10) $true
Assert-Acao 'AguardarDebounce' $false $t0 $t0.AddSeconds(5) @(10) $true
# Ciclo ativo sem PIDs proprios (painel reaproveitado): nao sobe de novo e para ao fechar.
Assert-Acao 'Nada' $true $null $t0 @() $false $true
Assert-Acao 'Parar' $false $t0 $t0.AddSeconds(20) @() $false $true

# Debounce: reabrir o Orca zera o instante de fechamento.
$d = Get-FechadoDesde -OrcaAberto $false -FechadoDesdeAtual $null -Agora $t0
if ($d -ne $t0) { throw 'Deveria registrar o primeiro instante fechado' }
$d = Get-FechadoDesde -OrcaAberto $false -FechadoDesdeAtual $d -Agora $t0.AddSeconds(9)
if ($d -ne $t0) { throw 'Nao deve mover o instante enquanto fechado' }
if ($null -ne (Get-FechadoDesde -OrcaAberto $true -FechadoDesdeAtual $d -Agora $t0)) { throw 'Orca aberto deve zerar' }
$script:n += 3

# PID reutilizado ou de outro nome nunca confere.
$reg = @{ nome = 'python'; inicio = '2026-12-23T10:00:00.0000000Z' }
if (-not (Test-PidConfere $reg @{ Name = 'python'; Inicio = '2026-12-23T10:00:00.0000000Z' })) { throw 'Deveria conferir' }
if (Test-PidConfere $reg @{ Name = 'python'; Inicio = '2026-12-23T11:00:00.0000000Z' }) { throw 'Inicio diferente' }
if (Test-PidConfere $reg @{ Name = 'game'; Inicio = '2026-12-23T10:00:00.0000000Z' }) { throw 'Nome diferente' }
if (Test-PidConfere $reg $null) { throw 'Processo ausente' }
$script:n += 4

# Arquivo sem BOM, sem caracteres nao ASCII, e escrita sem BOM.
$bytes = [IO.File]::ReadAllBytes((Join-Path $PSScriptRoot '../scripts/orca_ciclo.ps1'))
if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) { throw 'Script com BOM' }
if ($bytes | Where-Object { $_ -gt 127 }) { throw 'Script com bytes nao ASCII' }
$tmp = Join-Path ([IO.Path]::GetTempPath()) ("ciclo-test-" + [guid]::NewGuid().ToString('N') + '.json')
try {
    Write-Sem-Bom -Caminho $tmp -Texto '{"a":1}'
    $b = [IO.File]::ReadAllBytes($tmp)
    if ($b[0] -eq 0xEF) { throw 'Write-Sem-Bom gravou BOM' }
} finally { Remove-Item -LiteralPath $tmp -ErrorAction SilentlyContinue }
$script:n += 3

# -DryRun nao altera nada: -Stop com estado vazio apenas imprime.
$dir = Join-Path ([IO.Path]::GetTempPath()) ("ciclo-dry-" + [guid]::NewGuid().ToString('N'))
try {
    $out = & powershell.exe -NoProfile -File (Join-Path $PSScriptRoot '../scripts/orca_ciclo.ps1') -Stop -DryRun -EstadoDir $dir | Out-String
    if ($out -notmatch 'DryRun' -or $out -notmatch 'keepalive' -or $out -notmatch 'wsl.exe -t' -or $out -notmatch 'gateway stop \(sem --yes\)') { throw "DryRun inesperado: $out" }
    if (Test-Path $dir) { throw 'DryRun criou estado' }
} finally { Remove-Item -LiteralPath $dir -Recurse -ErrorAction SilentlyContinue }
$script:n++

# Decisao de reinicio pura.
if ((Get-ReinicioDecisao -Saudavel $true -UltimaTentativa $null -Agora $t0).reiniciar) { throw 'Saudavel nao reinicia' }
if (-not (Get-ReinicioDecisao -Saudavel $false -UltimaTentativa $null -Agora $t0).reiniciar) { throw 'Ausente reinicia' }
if ((Get-ReinicioDecisao -Saudavel $false -UltimaTentativa $t0 -Agora $t0.AddSeconds(30) -BackoffSegundos 45).reiniciar) { throw 'Backoff' }
if (-not (Get-ReinicioDecisao -Saudavel $false -UltimaTentativa $t0 -Agora $t0.AddSeconds(45) -BackoffSegundos 45).reiniciar) { throw 'Pos backoff' }
if ((Get-ReinicioDecisao -Saudavel $false -UltimaTentativa $null -Agora $t0 -Tentativas 10 -MaxTentativas 10).reiniciar) { throw 'Limite' }
$script:n += 5
$wslTxt = "  NAME            STATE           VERSION`r`n* Ubuntu-24.04    Stopped         2`r`n  Outra    Running 2"
if (-not (Test-DistroParadaTexto $wslTxt 'Ubuntu-24.04')) { throw 'Distro parada' }
if (Test-DistroParadaTexto $wslTxt 'Outra') { throw 'Distro rodando' }
if (Test-DistroParadaTexto $wslTxt 'Inexistente') { throw 'Distro inexistente' }
$script:n += 3

# Keepalive: deteccao por linha de comando e contagem so das raizes.
$ka = '"C:\WINDOWS\system32\wsl.exe" -d Ubuntu-24.04 -u root -- sleep infinity'
if (-not (Test-KeepAliveLinha $ka 'Ubuntu-24.04')) { throw 'Keepalive nao detectado' }
if (Test-KeepAliveLinha '"C:\WINDOWS\system32\wsl.exe" -d Ubuntu-24.04 -- sleep 5400' 'Ubuntu-24.04') { throw 'sleep de outro agente nao e keepalive' }
if (Test-KeepAliveLinha $ka 'Outra') { throw 'Distro errada' }
if ((Get-KeepAliveArgs 'Ubuntu-24.04') -join ' ' -ne '-d Ubuntu-24.04 -u root -- sleep infinity') { throw 'Args do keepalive' }
$procs = @(@{ ProcessId = 1; ParentProcessId = 9; CommandLine = $ka }, @{ ProcessId = 2; ParentProcessId = 1; CommandLine = $ka }, @{ ProcessId = 3; ParentProcessId = 9; CommandLine = 'wsl.exe -l -v' })
$r = @(Select-KeepAliveRaizes $procs 'Ubuntu-24.04')
if ($r.Count -ne 1 -or $r[0].ProcessId -ne 1) { throw "Raizes do keepalive: $($r.Count)" }
if (@(Select-KeepAliveRaizes @() 'Ubuntu-24.04').Count -ne 0) { throw 'Sem keepalive' }
$script:n += 6

# Invoke-CicloSaude com mocks: sem processos reais, estado em pasta temporaria.
$EstadoDir = Join-Path ([IO.Path]::GetTempPath()) ("ciclo-saude-" + [guid]::NewGuid().ToString('N'))
$script:mon = $true; $script:pai = $true; $script:wslParado = $false; $script:subidos = @()
function Test-MonitorVivo { $script:mon }
function Test-PainelVivo { $script:pai }
function Test-WslParado { $script:wslParado }
function Start-Monitor { $script:subidos += 'monitor'; @{ nome = 'powershell'; pid = 999001; inicio = 'x'; papel = 'monitor' } }
function Start-Painel { $script:subidos += 'painel'; @{ nome = 'python'; pid = 999002; inicio = 'x'; papel = 'painel' } }
function Start-Wsl { $script:subidos += 'wsl' }
$script:gw = $true
function Test-GatewayVivo { $script:gw }
function Start-Gateway { $script:subidos += 'gateway'; $null }
$script:ka = $true
function Test-KeepAliveVivo { $script:ka }
function Start-KeepAlive { $script:subidos += 'keepalive'; @{ nome = 'wsl'; pid = 999003; inicio = 'x'; papel = 'keepalive' } }
try {
    $script:Saude = @{}
    # Tudo saudavel: nada reiniciado.
    Invoke-CicloSaude -Agora $t0 | Out-Null
    if ($script:subidos.Count -ne 0) { throw "Saudavel reiniciado: $($script:subidos -join ',')" }
    if (Test-Path $EstadoDir) { throw 'Saudavel gravou estado' }
    # Monitor morto: reiniciado uma vez e PID registrado em ciclo.json.
    $script:mon = $false
    Invoke-CicloSaude -Agora $t0 | Out-Null
    if (($script:subidos -join ',') -ne 'monitor') { throw "Esperado monitor, veio $($script:subidos -join ',')" }
    $j = Get-Content -LiteralPath (Join-Path $EstadoDir 'ciclo.json') -Raw | ConvertFrom-Json
    if (-not $j.ativo -or @($j.processos | Where-Object { $_.pid -eq 999001 }).Count -ne 1) { throw 'PID do monitor nao registrado' }
    # Backoff: continua morto 10 s depois, nao reinicia; apos 45 s reinicia.
    Invoke-CicloSaude -Agora $t0.AddSeconds(10) | Out-Null
    if ($script:subidos.Count -ne 1) { throw 'Backoff desrespeitado' }
    Invoke-CicloSaude -Agora $t0.AddSeconds(46) | Out-Null
    if ($script:subidos.Count -ne 2) { throw 'Nao reiniciou apos backoff' }
    # WSL rodando nao e tocado; parado e iniciado.
    $script:mon = $true; $script:subidos = @(); $script:wslParado = $true
    Invoke-CicloSaude -Agora $t0.AddSeconds(200) | Out-Null
    if (($script:subidos -join ',') -ne 'wsl') { throw "Esperado wsl, veio $($script:subidos -join ',')" }
    # Keepalive ausente: reiniciado e registrado em ciclo.json.
    $script:wslParado = $false; $script:ka = $false; $script:subidos = @()
    Invoke-CicloSaude -Agora $t0.AddSeconds(300) | Out-Null
    if (($script:subidos -join ',') -ne 'keepalive') { throw "Esperado keepalive, veio $($script:subidos -join ',')" }
    $j = Get-Content -LiteralPath (Join-Path $EstadoDir 'ciclo.json') -Raw | ConvertFrom-Json
    if (@($j.processos | Where-Object { $_.papel -eq 'keepalive' }).Count -ne 1) { throw 'Keepalive nao registrado' }
    Invoke-CicloSaude -Agora $t0.AddSeconds(310) | Out-Null
    if ($script:subidos.Count -ne 1) { throw 'Backoff do keepalive' }
    # Gateway Hermes morto: reiniciado com backoff, sem PID proprio em ciclo.json.
    $script:ka = $true; $script:gw = $false; $script:subidos = @()
    Invoke-CicloSaude -Agora $t0.AddSeconds(400) | Out-Null
    if (($script:subidos -join ',') -ne 'gateway') { throw "Esperado gateway, veio $($script:subidos -join ',')" }
    Invoke-CicloSaude -Agora $t0.AddSeconds(420) | Out-Null
    if ($script:subidos.Count -ne 1) { throw 'Backoff do gateway' }
    Invoke-CicloSaude -Agora $t0.AddSeconds(446) | Out-Null
    if ($script:subidos.Count -ne 2) { throw 'Gateway nao reiniciou apos backoff' }
    # Voltou: tentativas zeradas e nada mais reiniciado.
    $script:gw = $true
    Invoke-CicloSaude -Agora $t0.AddSeconds(500) | Out-Null
    if ($script:subidos.Count -ne 2 -or $script:Saude['gateway'].tentativas -ne 0) { throw 'Gateway saudavel deve zerar tentativas' }
} finally { Remove-Item -LiteralPath $EstadoDir -Recurse -ErrorAction SilentlyContinue }
$script:n += 13

# Gateway Hermes: so o 'gateway run' do runtime Hermes conta.
$hh = 'C:\Users\x\AppData\Local\hermes'
$py = "$hh\tools\python-3.14\python.exe"
$gw = @(
    @{ ProcessId = 1; Name = 'python.exe'; ExecutablePath = $py; CommandLine = "$py -m hermes_cli.main --profile default gateway run --quiet" },
    @{ ProcessId = 2; Name = 'pythonw.exe'; ExecutablePath = "$hh\tools\py\pythonw.exe"; CommandLine = 'pythonw.exe -m hermes_cli.main gateway run' },
    @{ ProcessId = 3; Name = 'python.exe'; ExecutablePath = 'C:\Python312\python.exe'; CommandLine = 'python.exe -m hermes_cli.main gateway run' },
    @{ ProcessId = 4; Name = 'python.exe'; ExecutablePath = $py; CommandLine = "$py -m hermes_cli.main gateway status" },
    @{ ProcessId = 5; Name = 'python.exe'; ExecutablePath = $py; CommandLine = "$py -I -B dashboard/painel_local.py" },
    @{ ProcessId = 6; Name = 'cmd.exe'; ExecutablePath = "$hh\cmd.exe"; CommandLine = 'hermes_cli.main gateway run' }
)
$sel = @(Select-GatewayProcessos -Processos $gw -HermesHome $hh | ForEach-Object { $_.ProcessId })
if (($sel -join ',') -ne '1,2') { throw "Gateway selecionado: $($sel -join ',')" }
if (Test-GatewayLinha -Linha 'x gateway run' -Exe $py -HermesHome $hh) { throw 'Sem hermes_cli.main nao e gateway' }
$script:n += 2

# Stop-Gateway com mocks: gracioso sem --yes, recusa repetida ate o prazo e so entao forca.
$EstadoDir = Join-Path ([IO.Path]::GetTempPath()) ("ciclo-gw-" + [guid]::NewGuid().ToString('N'))
$script:gwVivos = @(); $script:cli = @(); $script:forcados = @(); $script:pararNoStop = $true
function Get-GatewayProcessos { $script:gwVivos }
function Invoke-HermesCli { param([string[]] $Argumentos, [string] $Rotulo, [switch] $Esperar, [int] $TimeoutSegundos)
    $script:cli += ($Argumentos -join ' ')
    if ($script:pararNoStop) { $script:gwVivos = @(); return 0 }
    return 1 }
function Stop-GatewayForcado { param($Processos) $script:forcados += @($Processos | ForEach-Object { $_.ProcessId }); $script:gwVivos = @() }
function Wait-Ciclo { param([int] $Segundos) }
try {
    if ((Stop-Gateway) -ne 'ausente' -or $script:cli.Count -ne 0) { throw 'Sem gateway nao chama o CLI' }
    $script:gwVivos = @(@{ ProcessId = 77 })
    if ((Stop-Gateway -PrazoSegundos 60) -ne 'parado') { throw 'Stop gracioso deveria parar' }
    if (($script:cli -join '|') -ne 'gateway stop') { throw "CLI inesperado: $($script:cli -join '|')" }
    if ($script:forcados.Count -ne 0) { throw 'Gracioso nao forca' }
    $script:gwVivos = @(@{ ProcessId = 78 }); $script:cli = @(); $script:pararNoStop = $false
    if ((Stop-Gateway -PrazoSegundos 30 -PassoSegundos 5) -ne 'forcado') { throw 'Recusa deveria forcar apos o prazo' }
    if ($script:cli.Count -ne 3 -or ($script:cli | Where-Object { $_ -match '--yes|-y\b|--interrupt' })) { throw "Stop repetido sem --yes: $($script:cli -join '|')" }
    if (($script:forcados -join ',') -ne '78') { throw 'Forcado deveria mirar o PID do gateway' }
} finally { Remove-Item -LiteralPath $EstadoDir -Recurse -ErrorAction SilentlyContinue }
$script:n += 7

# Dono unico: o monitor de VRAM nao inicia nem para o gateway.
$mon = Get-Content -LiteralPath (Join-Path $PSScriptRoot '../assets/scripts/hermes-vram.ps1') -Raw
if ($mon -match 'gateway\s+(ensure|stop|start|run)\b' -or $mon -match 'Ensure-HermesGateway|Stop-HermesGateway') { throw 'Monitor ainda e dono do gateway' }
$script:n++
"OK: $script:n verificacoes"
