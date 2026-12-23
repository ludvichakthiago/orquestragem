$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '../scripts/orca_ciclo.ps1')
$t0 = [datetime]'2026-12-23T10:00:00'
$script:n = 0
function Assert-Acao($esperada, $aberto, $desde, $agora, $pids, $motor) {
    $r = Get-CicloAcao -OrcaAberto $aberto -FechadoDesde $desde -Agora $agora -DebounceSegundos 20 -Pids $pids -TarefaMotorRodando $motor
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
    if ($out -notmatch 'DryRun' -or $out -notmatch 'wsl.exe -t') { throw "DryRun inesperado: $out" }
    if (Test-Path $dir) { throw 'DryRun criou estado' }
} finally { Remove-Item -LiteralPath $dir -Recurse -ErrorAction SilentlyContinue }
$script:n++
"OK: $script:n verificacoes"
