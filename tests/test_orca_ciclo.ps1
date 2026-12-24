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

# Modo jogo: validade pelo boot e entrada efetiva (logica pura).
$boot = [datetime]'2026-12-23T08:00:00Z'
if (-not (Test-ModoJogoValido @{ ativo = $true; desde = '2026-12-23T09:00:00.0000000Z' } $boot)) { throw 'Marca do boot atual vale' }
if (Test-ModoJogoValido @{ ativo = $true; desde = '2026-12-22T23:00:00.0000000Z' } $boot) { throw 'Marca de boot anterior nao vale' }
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
    # Marca de um boot anterior e descartada: a fabrica volta.
    $script:motorRodando = $false
    Write-Sem-Bom -Caminho (Join-Path $EstadoDir 'modo-jogo.json') -Texto '{"ativo":true,"desde":"1999-01-01T00:00:00Z","forcar":false}'
    Invoke-Voltas $st 235 235
    if (($script:acoes -join ',') -ne 'start' -or (Test-Path (Join-Path $EstadoDir 'modo-jogo.json'))) { throw "Marca antiga deveria ser descartada: $($script:acoes -join ',')" }
    # Sem modo jogo e Orca fechado: o fluxo antigo segue (debounce e parada).
    $script:acoes = @(); $script:orca = $false
    Invoke-Voltas $st 240 270
    if (($script:acoes -join ',') -ne 'stop') { throw "Orca fechado deveria parar: $($script:acoes -join ',')" }
} finally { Remove-Item -LiteralPath $EstadoDir -Recurse -ErrorAction SilentlyContinue }
$script:n += 10

# Atalhos reais numa pasta temporaria (nunca na Area de Trabalho durante o teste).
$dirAt = Join-Path ([IO.Path]::GetTempPath()) ("ciclo-atalhos-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $dirAt | Out-Null
try {
    $feitos = @(Install-Atalhos -Destino $dirAt)
    if ($feitos.Count -ne 2) { throw "Atalhos criados: $($feitos.Count)" }
    $sh = New-Object -ComObject WScript.Shell
    $l = $sh.CreateShortcut((Join-Path $dirAt 'Modo jogo.lnk'))
    if ($l.TargetPath -notmatch 'powershell\.exe$' -or $l.Arguments -notmatch 'orca_ciclo\.ps1" -ModoJogo' -or $l.Arguments -notmatch 'Hidden') { throw "Atalho Modo jogo: $($l.TargetPath) $($l.Arguments)" }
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
if ($ac.Execute -notmatch 'WindowsPowerShell\\v1\.0\\powershell\.exe$' -or $ac.Arguments -notmatch '-NonInteractive -WindowStyle Hidden' -or $ac.Arguments -notmatch '-File "C:\\x\\orca_ciclo\.ps1" -Watch$') { throw "Acao: $($ac.Arguments)" }
if ($def.Principal.LogonType -ne 'Interactive' -or $def.Principal.RunLevel -ne 'Limited') { throw 'Principal da tarefa' }
$out = & powershell.exe -NoProfile -File (Join-Path $PSScriptRoot '../scripts/orca_ciclo.ps1') -InstalarTarefa -DryRun | Out-String
if ($out -notmatch '\[DryRun\] registraria OrquestragemOrcaCiclo' -or $out -notmatch 'PT5M') { throw "DryRun da tarefa: $out" }
$script:n += 9
"OK: $script:n verificacoes"
