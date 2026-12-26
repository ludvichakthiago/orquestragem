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
# Limite com resfriamento: antes do prazo segue parado; depois abre nova rodada.
$r = Get-ReinicioDecisao -Saudavel $false -UltimaTentativa $t0 -Agora $t0.AddSeconds(1799) -Tentativas 10 -MaxTentativas 10 -LimiteEm $t0 -ResfriamentoSegundos 1800
if ($r.reiniciar -or $r.novaRodada) { throw 'Resfriamento ainda nao venceu' }
$r = Get-ReinicioDecisao -Saudavel $false -UltimaTentativa $t0 -Agora $t0.AddSeconds(1800) -Tentativas 10 -MaxTentativas 10 -LimiteEm $t0 -ResfriamentoSegundos 1800
if (-not $r.reiniciar -or -not $r.novaRodada) { throw "Resfriamento vencido deveria abrir nova rodada: $($r.motivo)" }
if ((Get-ReinicioDecisao -Saudavel $false -UltimaTentativa $t0 -Agora $t0.AddDays(1) -Tentativas 10 -MaxTentativas 10).reiniciar) { throw 'Sem LimiteEm o limite segura' }
if ((Get-ReinicioDecisao -Saudavel $false -UltimaTentativa $null -Agora $t0).novaRodada) { throw 'Reinicio comum nao e nova rodada' }
$script:n += 4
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
$script:TestGatewayVivoReal = ${function:Test-GatewayVivo}; $script:GetGatewayEstadoProcessoReal = ${function:Get-GatewayEstadoProcesso}; $script:InvokeCicloSaudeReal = ${function:Invoke-CicloSaude}; $script:StartReparoReal = ${function:Start-ReparoHermes}; $script:InvokeCicloPassoReal = ${function:Invoke-CicloPasso}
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
    $logS = Get-Content -LiteralPath (Join-Path $EstadoDir 'guardiao.log') -Raw
    if ($logS -notmatch ' reinicio reiniciando monitor \(tentativa 1/10\)' -or $logS -notmatch ' reinicio reiniciando gateway \(tentativa 2/10\)') { throw "Reinicios fora do guardiao.log: $logS" }
    if ($logS -notmatch ' saude gateway saudavel apos 2 tentativa') { throw 'Volta do gateway fora do log' }

    # Limite: 10 tentativas falham, AVISO uma vez no log; resfriamento de 30 min abre nova rodada.
    Remove-Item (Join-Path $EstadoDir 'guardiao.log')
    $script:gw = $false; $script:subidos = @(); $script:Saude = @{}
    $tl = $t0.AddHours(1)
    for ($k = 0; $k -lt 14; $k++) { Invoke-CicloSaude -Agora $tl.AddSeconds(46 * $k) | Out-Null }
    if ($script:subidos.Count -ne 10) { throw "Limite de 10 tentativas: $($script:subidos.Count)" }
    $logS = @(Get-Content -LiteralPath (Join-Path $EstadoDir 'guardiao.log'))
    $avisos = @($logS | Where-Object { $_ -match ' aviso AVISO: gateway sem reinicio: limite de tentativas atingido \(10\)' })
    if ($avisos.Count -ne 1) { throw "AVISO do limite no log: $($avisos.Count)" }
    $lim = $script:Saude['gateway'].limiteEm
    if ($null -eq $lim) { throw 'Instante do limite nao registrado' }
    Invoke-CicloSaude -Agora $lim.AddSeconds(1799) | Out-Null
    if ($script:subidos.Count -ne 10) { throw 'Resfriamento desrespeitado' }
    Invoke-CicloSaude -Agora $lim.AddSeconds(1800) | Out-Null
    if ($script:subidos.Count -ne 11 -or $script:Saude['gateway'].tentativas -ne 1) { throw "Nova rodada apos resfriamento: $($script:subidos.Count) $($script:Saude['gateway'].tentativas)" }
    if (-not (Select-String -LiteralPath (Join-Path $EstadoDir 'guardiao.log') -Pattern ' saude gateway: nova rodada de tentativas apos resfriamento de 30 min' -Quiet)) { throw 'Nova rodada fora do log' }
    if (-not (Select-String -LiteralPath (Join-Path $EstadoDir 'guardiao.log') -Pattern 'reiniciando gateway \(tentativa 1/10\)' -Quiet)) { throw 'Tentativa 1 da nova rodada fora do log' }
    # Falha ao subir vai para o log, mascarada.
    function Start-Gateway { throw 'ensure falhou token=abc999' }
    Invoke-CicloSaude -Agora $lim.AddSeconds(1900) | Out-Null
    $logS = Get-Content -LiteralPath (Join-Path $EstadoDir 'guardiao.log') -Raw
    if ($logS -notmatch ' falha Falha ao reiniciar gateway: ensure falhou token=\*\*\*' -or $logS -match 'abc999') { throw "Falha no log: $logS" }
    function Start-Gateway { $script:subidos += 'gateway'; $null }
    $script:gw = $true
} finally { Remove-Item -LiteralPath $EstadoDir -Recurse -ErrorAction SilentlyContinue }
$script:n += 23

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

# Modo jogo: validade pelo boot e entrada efetiva (logica pura).
$boot = [datetime]'2026-12-23T08:00:00Z'
if (-not (Test-ModoJogoValido @{ ativo = $true; desde = '2026-12-23T09:00:00.0000000Z' } $boot)) { throw 'Marca do boot atual vale' }
if (-not (Test-ModoJogoValido @{ ativo = $true; desde = '2026-12-22T23:00:00.0000000Z' } $boot)) { throw 'Marca de boot anterior continua valendo' }
if (Test-ModoJogoValido $null $boot) { throw 'Sem marca nao vale' }
if (Test-ModoJogoValido @{ ativo = $false; desde = '2026-12-23T09:00:00.0000000Z' } $boot) { throw 'Marca inativa' }
if (-not (Test-ModoJogoValido @{ ativo = $true; desde = 'lixo' } $boot)) { throw 'Data ilegivel mantem o modo jogo' }
if (-not (Test-ModoJogoValido @{ ativo = $true; desde = '2026-12-22T23:00:00Z' } $null)) { throw 'Sem boot conhecido mantem' }
$e = Get-CicloEntrada -OrcaAberto $true -ModoJogo $true -Forcar $false -TarefaMotorRodando $true
if ($e.aberto -or -not $e.motor) { throw 'Modo jogo fecha o Orca e mantem a protecao do motor' }
$e = Get-CicloEntrada -OrcaAberto $true -ModoJogo $true -Forcar $true -TarefaMotorRodando $true
if ($e.aberto -or $e.motor) { throw '-Forcar derruba a protecao do motor' }
$e = Get-CicloEntrada -OrcaAberto $false -ModoJogo $false -Forcar $true -TarefaMotorRodando $true
if (-not $e.motor) { throw '-Forcar sem modo jogo nao vale' }
$e = Get-CicloEntrada -OrcaAberto $true -ModoJogo $false -Forcar $false -TarefaMotorRodando $false
if (-not $e.aberto) { throw 'Sem modo jogo o Orca aberto conta' }
$sp = @(Get-AtalhosSpec -Script 'C:\x\orca_ciclo.ps1' -PowerShell 'ps.exe')
if (($sp | ForEach-Object { $_.nome }) -join '|' -ne 'Modo jogo|Voltar da fabrica') { throw 'Nomes dos atalhos' }
if ($sp[0].alvo -notmatch 'System32\\conhost\.exe$' -or $sp[0].args -notmatch '^--headless "ps\.exe" ' -or $sp[1].args -notmatch '^--headless ') { throw "Atalhos sem conhost headless: $($sp[0].alvo) $($sp[0].args)" }
if ($sp[0].args -notmatch '-WindowStyle Hidden' -or $sp[0].args -notmatch '-File "C:\\x\\orca_ciclo\.ps1" -ModoJogo' -or $sp[1].args -notmatch '-SairModoJogo') { throw "Args dos atalhos: $($sp[0].args)" }
$script:n += 13

# Invoke-CicloPasso com mocks: a marca do modo jogo dirige parar e subir.
$EstadoDir = Join-Path ([IO.Path]::GetTempPath()) ("ciclo-jogo-" + [guid]::NewGuid().ToString('N'))
$script:orca = $true; $script:motorRodando = $false; $script:acoes = @()
function Test-OrcaAberto { $script:orca }
function Test-TarefaMotorRodando { $script:motorRodando }
function Get-PidsVivos { @() }
function Get-BootEm { [datetime]'2000-01-01T00:00:00Z' }
function Invoke-CicloStart { $script:acoes += 'start'; Save-Ciclo -Processos @() -Ativo $true }
function Invoke-CicloStop { $script:acoes += 'stop'; Save-Ciclo -Processos @() -Ativo $false }
function Invoke-CicloSaude { param([datetime] $Agora) $script:acoes += 'saude' }
function Invoke-Voltas($estado, $de, $ate) { for ($s = $de; $s -le $ate; $s += 5) { Invoke-CicloPasso -Estado $estado -Agora $t0.AddSeconds($s) | Out-Null } }
try {
    $st = @{ fechadoDesde = $null; avisou = $false; jogo = $false }
    # Orca aberto, ciclo parado: sobe; depois so verifica saude.
    Invoke-Voltas $st 0 5
    if (($script:acoes -join ',') -ne 'start,saude') { throw "Subida: $($script:acoes -join ',')" }
    # Liga o modo jogo: espera o debounce (20 s) e para uma vez, com o Orca aberto.
    $Forcar = $false; Invoke-ModoJogo; $script:acoes = @()
    $m = Get-Content -LiteralPath (Join-Path $EstadoDir 'modo-jogo.json') -Raw | ConvertFrom-Json
    if (-not $m.ativo -or $m.forcar -or -not $m.desde) { throw 'Marca do modo jogo' }
    Invoke-Voltas $st 10 25
    if ($script:acoes.Count -ne 0) { throw "Modo jogo respeita o debounce: $($script:acoes -join ',')" }
    Invoke-Voltas $st 30 60
    if (($script:acoes -join ',') -ne 'stop') { throw "Modo jogo deveria parar uma vez: $($script:acoes -join ',')" }
    # Sai do modo jogo com o Orca aberto: sobe de novo.
    Invoke-SairModoJogo; $script:acoes = @()
    if (Test-Path (Join-Path $EstadoDir 'modo-jogo.json')) { throw 'Marca deveria sumir' }
    Invoke-Voltas $st 65 65
    if (($script:acoes -join ',') -ne 'start') { throw "Saida do modo jogo deveria subir: $($script:acoes -join ',')" }
    # Modo jogo com tarefa do motor: avisa e espera, sem parar.
    $script:motorRodando = $true; Invoke-ModoJogo; $script:acoes = @()
    Invoke-Voltas $st 70 200
    if ($script:acoes.Count -ne 0 -or -not $st.avisou) { throw "Tarefa do motor deveria adiar: $($script:acoes -join ',')" }
    # -Forcar: para mesmo com a tarefa do motor.
    $Forcar = $true; Invoke-ModoJogo; $Forcar = $false
    Invoke-Voltas $st 205 205
    if (($script:acoes -join ',') -ne 'stop') { throw "-Forcar deveria parar: $($script:acoes -join ',')" }
    # Modo jogo ja parado: nada sobe nem para.
    $script:acoes = @(); Invoke-Voltas $st 210 230
    if ($script:acoes.Count -ne 0) { throw 'Modo jogo parado nao sobe nada' }
    # Marca de um boot anterior continua valendo: com o Orca seguindo aberto, nada sobe.
    $script:motorRodando = $false
    $mj = Join-Path $EstadoDir 'modo-jogo.json'
    Write-Sem-Bom -Caminho $mj -Texto '{"ativo":true,"desde":"1999-01-01T00:00:00Z","forcar":false}'
    Invoke-Voltas $st 235 235
    if ($script:acoes.Count -ne 0 -or -not (Test-Path $mj)) { throw "Marca antiga deveria continuar: $($script:acoes -join ',')" }
    # Orca fecha e reabre: abrir o Orca desliga o modo jogo e a fabrica sobe.
    $script:orca = $false; Invoke-Voltas $st 236 236
    if ($script:acoes.Count -ne 0 -or -not (Test-Path $mj)) { throw 'Orca fechado nao mexe no modo jogo' }
    $script:orca = $true; Invoke-Voltas $st 237 237
    if (($script:acoes -join ',') -ne 'start' -or (Test-Path $mj)) { throw "Abrir o Orca deveria desligar o modo jogo e subir: $($script:acoes -join ',')" }
    if (-not (Select-String -LiteralPath (Join-Path $EstadoDir 'guardiao.log') -Pattern 'modo jogo desligado: Orca aberto' -Quiet)) { throw 'Desligamento pelo Orca fora do log' }
    # Primeira volta de um guardiao novo com o Orca ja aberto: so registra, nao desliga.
    Write-Sem-Bom -Caminho $mj -Texto '{"ativo":true,"desde":"1999-01-01T00:00:00Z","forcar":false}'
    $st2 = @{ fechadoDesde = $null; avisou = $false; jogo = $false }
    Invoke-CicloPasso -Estado $st2 -Agora $t0.AddSeconds(238) | Out-Null
    if (-not (Test-Path $mj)) { throw 'Guardiao novo com o Orca aberto nao deveria desligar o modo jogo' }
    Remove-Item -LiteralPath $mj -Force
    $script:acoes = @()
    # Sem modo jogo e Orca fechado: o fluxo antigo segue (debounce e parada).
    $script:acoes = @(); $script:orca = $false
    Invoke-Voltas $st 240 270
    if (($script:acoes -join ',') -ne 'stop') { throw "Orca fechado deveria parar: $($script:acoes -join ',')" }
    # Orca reaberto com o gateway no limite: nova rodada imediata, anotada no guardiao.log.
    $script:Saude = @{ gateway = @{ ultima = $t0; tentativas = 10; avisou = $true; limiteEm = $t0 }; painel = @{ ultima = $null; tentativas = 0 } }
    $script:orca = $true; Invoke-Voltas $st 275 275
    if ($script:Saude.Count -ne 0) { throw 'Reabrir o Orca deveria zerar as tentativas' }
    if (-not (Select-String -LiteralPath (Join-Path $EstadoDir 'guardiao.log') -Pattern ' saude nova rodada de tentativas \(orca reaberto ou modo jogo desligado\): gateway$' -Quiet)) { throw 'Nova rodada da reabertura fora do log' }
    # Modo jogo desligado com o Orca aberto tambem abre nova rodada; aberto -> aberto nao zera.
    $script:Saude = @{ gateway = @{ tentativas = 10; avisou = $true; limiteEm = $t0 } }
    Invoke-Voltas $st 280 280
    if ($script:Saude['gateway'].tentativas -ne 10) { throw 'Orca seguindo aberto nao zera' }
    $Forcar = $false; Invoke-ModoJogo; Invoke-Voltas $st 285 285; Invoke-SairModoJogo; Invoke-Voltas $st 290 290
    if ($script:Saude.Count -ne 0) { throw 'Sair do modo jogo deveria zerar as tentativas' }
    $lj = Get-Content -LiteralPath (Join-Path $EstadoDir 'guardiao.log') -Raw
    if ($lj -notmatch ' modo-jogo modo jogo ligado' -or $lj -notmatch ' modo-jogo modo jogo desligado') { throw 'Modo jogo fora do guardiao.log' }
    if ($lj -notmatch ' aviso AVISO: tarefa do motor em execucao') { throw 'AVISO da tarefa do motor fora do guardiao.log' }
} finally { Remove-Item -LiteralPath $EstadoDir -Recurse -ErrorAction SilentlyContinue }
$script:n += 16

# Gateway vivo pelo gateway_state.json (CommandLine ilegivel): logica pura.
$hh2 = 'C:\Users\x\AppData\Local\hermes'
$agoraG = [datetime]'2026-12-24T15:08:30-03:00'
$estG = [pscustomobject]@{ pid = 231672; kind = 'hermes-gateway'; gateway_state = 'running'; hermes_home = 'c:\users\x\appdata\local\hermes'; start_time = 179813566264; updated_at = '2026-12-24T18:07:57.021734+00:00' }
$procG = @{ Name = 'python'; InicioCentis = 179813566300 }
if (-not (Test-GatewayEstadoValido $estG $procG $agoraG $hh2)) { throw 'Estado valido do gateway' }
if (-not (Test-GatewayEstadoValido $estG @{ Name = 'pythonw.exe'; InicioCentis = $null } $agoraG $hh2)) { throw 'Inicio ilegivel com heartbeat recente vale' }
if (Test-GatewayEstadoValido $estG @{ Name = 'python'; InicioCentis = 179813566264 + 500 } $agoraG $hh2) { throw 'PID reutilizado (inicio diferente)' }
if (Test-GatewayEstadoValido $estG @{ Name = 'notepad'; InicioCentis = $null } $agoraG $hh2) { throw 'Processo que nao e python' }
if (Test-GatewayEstadoValido $estG $null $agoraG $hh2) { throw 'PID morto' }
if (Test-GatewayEstadoValido $estG $procG $agoraG.AddMinutes(3) $hh2) { throw 'Heartbeat velho' }
if (Test-GatewayEstadoValido $estG $procG $agoraG 'C:\outro\hermes') { throw 'Outro HermesHome' }
$estP = $estG.PSObject.Copy(); $estP.gateway_state = 'stopped'
if (Test-GatewayEstadoValido $estP $procG $agoraG $hh2) { throw 'Gateway parado' }
$estP = $estG.PSObject.Copy(); $estP.updated_at = 'lixo'
if (Test-GatewayEstadoValido $estP $procG $agoraG $hh2) { throw 'updated_at ilegivel' }
$script:n += 9

# Test-GatewayVivo real: sem processo visivel pela linha de comando, o gateway_state.json decide.
$hhTmp = Join-Path ([IO.Path]::GetTempPath()) ("ciclo-hh-" + [guid]::NewGuid().ToString('N'))
$hhAntes = $script:HermesHome; $script:HermesHome = $hhTmp
New-Item -ItemType Directory -Path $hhTmp | Out-Null
function Get-GatewayProcessos { @() }
$script:gwProc = $null; $script:gwProcPid = 0
function Get-GatewayEstadoProcesso { param([int] $ProcessId) $script:gwProcPid = $ProcessId; $script:gwProc }
try {
    if (& $script:TestGatewayVivoReal) { throw 'Sem arquivo e sem processo nao ha gateway' }
    $agoraU = (Get-Date).ToUniversalTime().ToString('o')
    Write-Sem-Bom -Caminho (Join-Path $hhTmp 'gateway_state.json') -Texto ('{"pid":4242,"kind":"hermes-gateway","gateway_state":"running","hermes_home":"' + ($hhTmp -replace '\\', '\\') + '","start_time":100,"updated_at":"' + $agoraU + '"}')
    $script:gwProc = @{ Name = 'python'; InicioCentis = 150 }
    if (-not (& $script:TestGatewayVivoReal) -or $script:gwProcPid -ne 4242) { throw 'gateway_state.json valido deveria contar como vivo' }
    $script:gwProc = $null
    if (& $script:TestGatewayVivoReal) { throw 'PID do arquivo morto nao conta' }
    Write-Sem-Bom -Caminho (Join-Path $hhTmp 'gateway_state.json') -Texto '{corrompido'
    if (& $script:TestGatewayVivoReal) { throw 'Arquivo corrompido nao conta' }
} finally { $script:HermesHome = $hhAntes; Remove-Item -LiteralPath $hhTmp -Recurse -ErrorAction SilentlyContinue }
# Leitura do processo: nome e inicio em centissegundos (mesma escala do start_time do Hermes).
$eu = & $script:GetGatewayEstadoProcessoReal -ProcessId $PID
$esperado = [long][Math]::Floor(([DateTimeOffset](Get-Process -Id $PID).StartTime).ToUnixTimeMilliseconds() / 10)
if ($eu.Name -ne 'powershell' -or [Math]::Abs($eu.InicioCentis - $esperado) -gt 1) { throw "Processo do estado: $($eu.Name) $($eu.InicioCentis) vs $esperado" }
if ($null -ne (& $script:GetGatewayEstadoProcessoReal -ProcessId 999999991)) { throw 'PID inexistente' }
$script:n += 6

# Atalhos reais numa pasta temporaria (nunca na Area de Trabalho durante o teste).
$dirAt = Join-Path ([IO.Path]::GetTempPath()) ("ciclo-atalhos-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $dirAt | Out-Null
try {
    $feitos = @(Install-Atalhos -Destino $dirAt)
    if ($feitos.Count -ne 2) { throw "Atalhos criados: $($feitos.Count)" }
    $sh = New-Object -ComObject WScript.Shell
    $l = $sh.CreateShortcut((Join-Path $dirAt 'Modo jogo.lnk'))
    if ($l.TargetPath -notmatch 'conhost\.exe$' -or $l.Arguments -notmatch '^--headless ' -or $l.Arguments -notmatch 'orca_ciclo\.ps1" -ModoJogo' -or $l.Arguments -notmatch 'Hidden') { throw "Atalho Modo jogo: $($l.TargetPath) $($l.Arguments)" }
    $l = $sh.CreateShortcut((Join-Path $dirAt 'Voltar da fabrica.lnk'))
    if ($l.Arguments -notmatch '-SairModoJogo') { throw 'Atalho Voltar da fabrica' }
} finally { Remove-Item -LiteralPath $dirAt -Recurse -ErrorAction SilentlyContinue }
$script:n += 3

# Dono unico: o monitor de VRAM nao inicia nem para o gateway.
$mon = Get-Content -LiteralPath (Join-Path $PSScriptRoot '../assets/scripts/hermes-vram.ps1') -Raw
if ($mon -match 'gateway\s+(ensure|stop|start|run)\b' -or $mon -match 'Ensure-HermesGateway|Stop-HermesGateway') { throw 'Monitor ainda e dono do gateway' }
$script:n++

# guardiao.log: texto protegido (uma linha, sem tokens, limitado).
$p = Protect-LogTexto "falhou`r`nGH_TOKEN=ghp_abcdefghijklmnop token: xyz123 Authorization: Bearer abc.def senha=segredo1 sk-abcdef123456"
if ($p -match "[`r`n]" -or $p -match 'ghp_abcdef|xyz123|abc\.def|segredo1|sk-abcdef') { throw "Log com segredo: $p" }
if ($p -notmatch '^falhou ') { throw "Texto do log perdido: $p" }
if ((Protect-LogTexto ('x' * 1000)).Length -gt 403) { throw 'Log sem limite de tamanho' }
if ((Protect-LogTexto $null) -ne '') { throw 'Texto nulo' }
$script:n += 4

# guardiao.log: DryRun nao grava; rotacao para .1 ao passar do limite.
$EstadoDir = Join-Path ([IO.Path]::GetTempPath()) ("ciclo-log-" + [guid]::NewGuid().ToString('N'))
$logF = Join-Path $EstadoDir 'guardiao.log'
try {
    $DryRun = $true; Write-GuardiaoLog 'inicio' 'x'; $DryRun = $false
    if (Test-Path $EstadoDir) { throw 'DryRun gravou guardiao.log' }
    $limite = $script:LogMaxBytes; $script:LogMaxBytes = 300
    for ($k = 0; $k -lt 12; $k++) { Write-GuardiaoLog 'teste' ('linha ' + $k + ' ' + ('y' * 40)) }
    $script:LogMaxBytes = $limite
    if (-not (Test-Path ($logF + '.1'))) { throw 'Log nao girou' }
    # Confere antes de cada escrita: cada arquivo passa do limite no maximo por uma linha.
    if ((Get-Item $logF).Length -gt 450 -or (Get-Item ($logF + '.1')).Length -gt 450 -or (Get-Item ($logF + '.1')).Length -lt 300) { throw 'Rotacao com tamanho errado' }
    if (@(Get-ChildItem $EstadoDir -Filter 'guardiao.log*').Count -ne 2) { throw 'Rotacao deve manter so um arquivo antigo' }
    $b = [IO.File]::ReadAllBytes($logF); if ($b[0] -eq 0xEF) { throw 'guardiao.log com BOM' }
    if ((Get-Content $logF -TotalCount 1) -notmatch '^\d{4}-\d\d-\d\dT\S+ pid=\d+ teste linha \d+') { throw "Formato da linha: $(Get-Content $logF -TotalCount 1)" }

    # Tratador C# dos sinais do console anota CTRL_CLOSE (o caso de 0xC000013A).
    Remove-Item $logF, ($logF + '.1') -Force
    Register-GuardiaoSinais
    if (-not ('OrquestragemGuardiaoSinal' -as [type])) { throw 'Tipo do tratador de sinais nao carregou' }
    [void][OrquestragemGuardiaoSinal]::Tratar(2)
    if ([OrquestragemGuardiaoSinal]::Tratar(0)) { throw 'Tratador deve manter o comportamento padrao (false)' }
    $txt = Get-Content $logF -Raw
    if ($txt -notmatch 'sinal CTRL_CLOSE_EVENT' -or $txt -notmatch 'sinal CTRL_C_EVENT') { throw "Sinal nao anotado: $txt" }
    if ([OrquestragemGuardiaoSinal]::Nome(6) -ne 'CTRL_SHUTDOWN_EVENT' -or [OrquestragemGuardiaoSinal]::Nome(5) -ne 'CTRL_LOGOFF_EVENT') { throw 'Nomes dos sinais' }
} finally { Remove-Item -LiteralPath $EstadoDir -Recurse -ErrorAction SilentlyContinue }
$script:n += 9

# Invoke-CicloWatch com mocks: inicio, acoes Subir/Parar, fim normal; excecao com mensagem e linha.
$EstadoDir = Join-Path ([IO.Path]::GetTempPath()) ("ciclo-watchlog-" + [guid]::NewGuid().ToString('N'))
$logF = Join-Path $EstadoDir 'guardiao.log'
$script:MutexNome = 'Local\OrquestragemCicloTeste-' + [guid]::NewGuid().ToString('N')
$IntervaloSegundos = 0
function Register-GuardiaoSinais { $script:sinais++ }
function Get-GuardiaoOrigem { 'ppid=1 pai=teste.exe' }
$script:passos = @('Subir', 'Nada', 'Parar'); $script:k = 0; $script:sinais = 0
function Invoke-CicloPasso { param([hashtable] $Estado, [datetime] $Agora) $script:k++; $script:passos[$script:k - 1] }
try {
    $MaxIteracoes = 3
    Invoke-CicloWatch
    $ls = @(Get-Content $logF)
    $ev = @($ls | ForEach-Object { ($_ -split ' ')[2] })
    if (($ev -join ',') -ne 'inicio,acao,acao,fim') { throw "Eventos do log: $($ev -join ',')" }
    if ($ls[0] -notmatch 'inicio ppid=1 pai=teste\.exe intervalo=0s' -or $ls[1] -notmatch 'acao Subir$' -or $ls[2] -notmatch 'acao Parar$') { throw "Linhas: $($ls -join ' | ')" }
    if ($ls[3] -notmatch 'fim normal \(MaxIteracoes=3\)$') { throw "Fim normal: $($ls[3])" }
    if ($script:sinais -ne 1) { throw 'Watch deve registrar o tratador de sinais' }
    # Excecao: anotada com tipo, mensagem e linha, sem segredo; o fim diz excecao e o erro sobe.
    Remove-Item $logF
    function Invoke-CicloPasso { param([hashtable] $Estado, [datetime] $Agora) throw 'falha simulada token=abc123' }
    $subiu = $false
    try { Invoke-CicloWatch } catch { $subiu = $_.Exception.Message -match 'falha simulada' }
    if (-not $subiu) { throw 'Excecao do -Watch deve subir' }
    $ls = @(Get-Content $logF)
    $ex = @($ls | Where-Object { $_ -match ' excecao ' })
    if ($ex.Count -ne 1 -or $ex[0] -notmatch 'falha simulada token=\*\*\*' -or $ex[0] -notmatch 'linha test_orca_ciclo\.ps1:\d+: ') { throw "Excecao no log: $($ls -join ' | ')" }
    if ($ex[0] -match 'abc123') { throw 'Segredo da excecao no log' }
    if ($ls[-1] -notmatch ' fim excecao$') { throw "Fim apos excecao: $($ls[-1])" }
    # Mutex liberado mesmo apos excecao: uma nova volta roda.
    $script:passos = @('Nada'); $script:k = 0; $MaxIteracoes = 1
    function Invoke-CicloPasso { param([hashtable] $Estado, [datetime] $Agora) $script:k++; $script:passos[$script:k - 1] }
    Invoke-CicloWatch
    if ((Get-Content $logF -Tail 1) -notmatch 'fim normal') { throw 'Mutex nao foi liberado apos a excecao' }
} finally { Remove-Item -LiteralPath $EstadoDir -Recurse -ErrorAction SilentlyContinue; $MaxIteracoes = 0 }
$script:n += 10

# Reparo do Hermes agendado: decisao pura.
if ((Get-ReparoAcao -Pendente $true -Andamento $false -AndamentoVivo $false -OrcaFechado $true -CicloParado $true -GatewayVivo $false) -ne 'Lancar') { throw 'Pedido com tudo parado lanca' }
if ((Get-ReparoAcao -Pendente $true -Andamento $false -AndamentoVivo $false -OrcaFechado $false -CicloParado $true -GatewayVivo $false) -ne 'Nada') { throw 'Orca aberto (ou modo jogo) nao lanca' }
if ((Get-ReparoAcao -Pendente $true -Andamento $false -AndamentoVivo $false -OrcaFechado $true -CicloParado $false -GatewayVivo $false) -ne 'Nada') { throw 'Ciclo ativo nao lanca' }
if ((Get-ReparoAcao -Pendente $true -Andamento $false -AndamentoVivo $false -OrcaFechado $true -CicloParado $true -GatewayVivo $true) -ne 'AdiarGateway') { throw 'Gateway vivo adia' }
if ((Get-ReparoAcao -Pendente $false -Andamento $false -AndamentoVivo $false -OrcaFechado $true -CicloParado $true -GatewayVivo $false) -ne 'Nada') { throw 'Sem pedido nada' }
if ((Get-ReparoAcao -Pendente $true -Andamento $true -AndamentoVivo $true -OrcaFechado $false -CicloParado $false -GatewayVivo $false) -ne 'Aguardar') { throw 'Reparo vivo aguarda mesmo com Orca aberto' }
if ((Get-ReparoAcao -Pendente $true -Andamento $true -AndamentoVivo $false -OrcaFechado $false -CicloParado $false -GatewayVivo $false) -ne 'Concluir') { throw 'Reparo terminado conclui' }
$sr = Get-AtalhoReparoSpec -Script 'C:\x\orca_ciclo.ps1' -PowerShell 'ps.exe'
if ($sr.alvo -notmatch 'conhost\.exe$' -or $sr.args -notmatch '^--headless "ps\.exe" ' -or $sr.args -notmatch '-WindowStyle Hidden' -or $sr.args -notmatch '-AgendarReparoHermes -Notificar$') { throw "Atalho do reparo: $($sr.args)" }
$script:n += 8

# Reparo agendado no -Watch com stub: Orca fecha -> para -> lanca uma vez; Orca reabre durante o
# reparo -> gateway segurado, reparo intocado; fim com sucesso apaga o pedido; falha vira falhou.json.
$EstadoDir = Join-Path ([IO.Path]::GetTempPath()) ("ciclo-reparo-" + [guid]::NewGuid().ToString('N'))
$script:lancados = @(); $script:notas = @(); $script:paradas = 0
$script:eu = Get-ProcessoInfo -ProcessId $PID
function Start-ReparoHermes { param([bool] $DryRunReparo) $script:lancados += $DryRunReparo; @{ nome = $script:eu.Name; pid = $PID; inicio = $script:eu.Inicio } }
function Show-NotificacaoReparo { param([string] $Texto) $script:notas += $Texto }
function Invoke-CicloPasso { param([hashtable] $Estado, [datetime] $Agora) & $script:InvokeCicloPassoReal -Estado $Estado -Agora $Agora }
function Invoke-CicloStop { $script:acoes += 'stop'; Save-Ciclo -Processos @() -Ativo $false }
function Invoke-CicloSaude { param([datetime] $Agora) $script:acoes += 'saude'; & $script:InvokeCicloSaudeReal -Agora $Agora | Out-Null }
$script:gw = $false; $script:mon = $true; $script:pai = $true; $script:ka = $true; $script:wslParado = $false; $script:Saude = @{}
function Stop-Process { throw 'o guardiao nunca encerra o reparo' }
try {
    $st = @{ fechadoDesde = $null; avisou = $false; jogo = $false }
    $script:orca = $true; $script:acoes = @(); $script:subidos = @()
    Invoke-Voltas $st 0 0
    $DryRunReparo = $true; Invoke-AgendarReparo; $DryRunReparo = $false
    $ped = Get-Content -LiteralPath (Get-ReparoCaminho 'pendente') -Raw | ConvertFrom-Json
    if (-not $ped.dryRun -or -not $ped.pedidoEm) { throw 'Pedido do reparo' }
    # Orca aberto: nada lanca.
    Invoke-Voltas $st 5 10
    if ($script:lancados.Count -ne 0) { throw 'Reparo lancado com o Orca aberto' }
    # Modo jogo com o Orca aberto: para a fabrica mas nao lanca o reparo.
    $Forcar = $false; Invoke-ModoJogo; Invoke-Voltas $st 15 60
    if ($script:lancados.Count -ne 0 -or $script:acoes -notcontains 'stop') { throw "Modo jogo nao lanca o reparo: $($script:acoes -join ',')" }
    Invoke-SairModoJogo; $script:acoes = @(); Invoke-Voltas $st 65 65
    # Orca fecha: debounce, Parar e entao lanca uma unica vez (gateway ja morto).
    $script:orca = $false; $script:acoes = @()
    Invoke-Voltas $st 70 85
    if ($script:lancados.Count -ne 0) { throw 'Reparo antes do debounce' }
    Invoke-Voltas $st 90 120
    if (($script:acoes -join ',') -ne 'stop' -or $script:lancados.Count -ne 1 -or -not $script:lancados[0]) { throw "Parar e lancar uma vez: $($script:acoes -join ',') lancados=$($script:lancados.Count)" }
    $and = Get-Content -LiteralPath (Get-ReparoCaminho 'andamento') -Raw | ConvertFrom-Json
    if ($and.pid -ne $PID -or -not $and.desde) { throw 'Andamento do reparo' }
    if (-not (Test-ReparoEmAndamento)) { throw 'Reparo deveria constar em andamento' }
    # Orca reabre durante o reparo: sobe o resto, gateway segurado, reparo intocado.
    $script:orca = $true; $script:acoes = @(); $script:subidos = @()
    Invoke-Voltas $st 125 400
    if ($script:acoes[0] -ne 'start' -or $script:subidos -contains 'gateway' -or $script:lancados.Count -ne 1) { throw "Gateway subiu durante o reparo: $($script:subidos -join ',')" }
    if (-not (Test-Path (Get-ReparoCaminho 'andamento')) -or -not (Test-Path (Get-ReparoCaminho 'pendente'))) { throw 'Reparo em andamento perdeu estado' }
    # Reparo termina com sucesso (involucro grava o resultado; PID deixa de conferir).
    Write-Sem-Bom -Caminho (Get-ReparoCaminho 'andamento') -Texto '{"pid":999999991,"nome":"powershell","inicio":"x","desde":"2026-12-23T10:00:00Z"}'
    Write-Sem-Bom -Caminho (Get-ReparoCaminho 'resultado') -Texto '{"codigo":0,"erro":"","backup":"C:\\x\\backups\\reparo-1","dryRun":true}'
    $script:subidos = @(); Invoke-Voltas $st 405 405
    foreach ($tp in 'pendente', 'andamento', 'resultado', 'falhou') { if (Test-Path (Get-ReparoCaminho $tp)) { throw "Sucesso deveria limpar $tp" } }
    if ($script:notas.Count -ne 1 -or $script:notas[0] -notmatch 'sucesso') { throw "Notificacao de sucesso: $($script:notas -join '|')" }
    # Processo do reparo terminado: o gateway volta a ser cuidado ja nessa volta.
    if ($script:subidos -notcontains 'gateway') { throw 'Gateway deveria subir depois do reparo' }
    $lr = Get-Content -LiteralPath (Join-Path $EstadoDir 'guardiao.log') -Raw
    if ($lr -notmatch ' reparo agendado \(dryRun=True\)' -or $lr -notmatch ' reparo iniciado: reparar_hermes\.ps1 \(dryRun=True\)' -or $lr -notmatch ' reparo concluido com sucesso \(dry run\)\. log/backup: C:\\x\\backups\\reparo-1') { throw "Resumo do reparo no log: $lr" }

    # Falha: pedido vira falhou.json com motivo e nao repete; gateway vivo apos parar adia.
    Invoke-AgendarReparo
    $script:orca = $false; $script:gw = $true; $script:acoes = @()
    Invoke-Voltas $st 415 460
    if ($script:lancados.Count -ne 1) { throw 'Gateway vivo deveria adiar o reparo' }
    if (-not (Select-String -LiteralPath (Join-Path $EstadoDir 'guardiao.log') -Pattern ' reparo adiado: gateway Hermes ainda vivo' -Quiet)) { throw 'Adiamento fora do log' }
    $script:gw = $false; Invoke-Voltas $st 465 465
    if ($script:lancados.Count -ne 2 -or $script:lancados[1]) { throw 'Reparo real (sem dry run) deveria lancar apos o gateway sair' }
    Write-Sem-Bom -Caminho (Get-ReparoCaminho 'andamento') -Texto '{"pid":999999991,"nome":"powershell","inicio":"x"}'
    Write-Sem-Bom -Caminho (Get-ReparoCaminho 'resultado') -Texto '{"codigo":3,"erro":"","backup":""}'
    Invoke-Voltas $st 470 470
    $fl = Get-Content -LiteralPath (Get-ReparoCaminho 'falhou') -Raw | ConvertFrom-Json
    if ($fl.codigo -ne 3 -or $fl.motivo -notmatch 'hermes update falhou' -or -not $fl.pedidoEm) { throw "Falhou.json: $($fl | ConvertTo-Json -Compress)" }
    if ((Test-Path (Get-ReparoCaminho 'pendente')) -or (Test-Path (Get-ReparoCaminho 'andamento'))) { throw 'Falha deveria tirar o pedido e o andamento' }
    if ($script:notas[-1] -notmatch 'falhou') { throw 'Notificacao de falha' }
    Invoke-Voltas $st 475 600
    if ($script:lancados.Count -ne 2) { throw 'Falha nao repete sozinha' }
    # Involucro morto sem resultado: falha explicita.
    Invoke-AgendarReparo
    if (Test-Path (Get-ReparoCaminho 'falhou')) { throw 'Novo pedido substitui o falhou.json' }
    Invoke-Voltas $st 605 605
    Write-Sem-Bom -Caminho (Get-ReparoCaminho 'andamento') -Texto '{"pid":999999991,"nome":"powershell","inicio":"x"}'
    Invoke-Voltas $st 610 610
    if (((Get-Content -LiteralPath (Get-ReparoCaminho 'falhou') -Raw | ConvertFrom-Json).motivo) -notmatch 'sem resultado') { throw 'Involucro sem resultado' }
} finally { Remove-Item function:\Stop-Process -ErrorAction SilentlyContinue; Remove-Item -LiteralPath $EstadoDir -Recurse -ErrorAction SilentlyContinue }
$script:n += 22

# Involucro real (-ExecutarReparoHermes) com stub: processo oculto em BelowNormal, codigo e -DryRun repassados.
$EstadoDir = Join-Path ([IO.Path]::GetTempPath()) ("ciclo-reparo-e2e-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $EstadoDir | Out-Null
$stub = Join-Path $EstadoDir 'stub_reparo.ps1'
Write-Sem-Bom -Caminho $stub -Texto ("param([switch] `$DryRun)`r`n[IO.File]::WriteAllText((Join-Path `$PSScriptRoot 'stub.txt'), ('dry=' + [bool]`$DryRun + ' prio=' + (Get-Process -Id `$PID).PriorityClass))`r`nexit ([int](Get-Content (Join-Path `$PSScriptRoot 'codigo.txt')))")
$reparoAntes = $script:ReparoPs1; $script:ReparoPs1 = $stub
try {
    '0' | Set-Content (Join-Path $EstadoDir 'codigo.txt')
    $r = & $script:StartReparoReal -DryRunReparo $true
    $pr = Get-Process -Id $r.pid
    if (-not $pr.WaitForExit(60000)) { throw 'Involucro nao terminou' }
    $res = Get-Content -LiteralPath (Get-ReparoCaminho 'resultado') -Raw | ConvertFrom-Json
    if ($res.codigo -ne 0 -or -not $res.dryRun) { throw "Resultado do involucro: $($res | ConvertTo-Json -Compress)" }
    $sx = Get-Content (Join-Path $EstadoDir 'stub.txt') -Raw
    if ($sx -ne 'dry=True prio=BelowNormal') { throw "Stub viu: $sx" }
    # Codigo de falha repassado (in-process, sem -DryRun).
    '4' | Set-Content (Join-Path $EstadoDir 'codigo.txt')
    $DryRunReparo = $false
    if ((@(Invoke-ExecutarReparo)[-1]) -ne 4) { throw 'Codigo do involucro' }
    if ((Get-Content -LiteralPath (Get-ReparoCaminho 'resultado') -Raw | ConvertFrom-Json).codigo -ne 4) { throw 'Resultado com codigo 4' }
} finally { $script:ReparoPs1 = $reparoAntes; Remove-Item -LiteralPath $EstadoDir -Recurse -ErrorAction SilentlyContinue }
$script:n += 5

# Tarefa do guardiao: logon + repeticao sem fim, IgnoreNew, sem limite, nao para na bateria.
$def = New-TarefaGuardiaoDefinicao -Script 'C:\x\orca_ciclo.ps1' -Inicio $t0
if (@($def.Triggers).Count -ne 2) { throw "Gatilhos: $(@($def.Triggers).Count)" }
foreach ($tg in $def.Triggers) {
    if ($tg.Repetition.Interval -ne 'PT5M' -or $tg.Repetition.Duration) { throw "Repeticao: $($tg.Repetition.Interval) $($tg.Repetition.Duration)" }
}
if ($def.Triggers[0].CimClass.CimClassName -ne 'MSFT_TaskLogonTrigger' -or $def.Triggers[1].CimClass.CimClassName -ne 'MSFT_TaskTimeTrigger') { throw 'Tipos dos gatilhos' }
$cf = $def.Settings
if ($cf.MultipleInstances -ne 'IgnoreNew' -or $cf.ExecutionTimeLimit -ne 'PT0S' -or $cf.DisallowStartIfOnBatteries -or $cf.StopIfGoingOnBatteries) { throw 'Configuracao da tarefa' }
if ($cf.RestartCount -ne 3 -or $cf.RestartInterval -ne 'PT1M' -or $cf.RunOnlyIfIdle) { throw 'Reinicio/ociosidade' }
$ac = $def.Actions[0]
if ($ac.Execute -notmatch 'System32\\conhost\.exe$' -or $ac.Arguments -notmatch '^--headless ".*WindowsPowerShell\\v1\.0\\powershell\.exe" ' -or $ac.Arguments -notmatch '-NonInteractive -WindowStyle Hidden' -or $ac.Arguments -notmatch '-File "C:\\x\\orca_ciclo\.ps1" -Watch$') { throw "Acao: $($ac.Arguments)" }
if ($def.Principal.LogonType -ne 'Interactive' -or $def.Principal.RunLevel -ne 'Limited') { throw 'Principal da tarefa' }
$out = & powershell.exe -NoProfile -File (Join-Path $PSScriptRoot '../scripts/orca_ciclo.ps1') -InstalarTarefa -DryRun | Out-String
if ($out -notmatch '\[DryRun\] registraria OrquestragemOrcaCiclo' -or $out -notmatch 'PT5M') { throw "DryRun da tarefa: $out" }
$script:n += 9
"OK: $script:n verificacoes"
