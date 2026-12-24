$ErrorActionPreference = 'Stop'
$scriptPath = Join-Path $PSScriptRoot '../scripts/reparar_hermes.ps1'
. $scriptPath
$script:n = 0
function Assert-Verdade($cond, $msg) { if (-not $cond) { throw "Falhou: $msg" }; $script:n++ }

# Orca aberto: so o executavel esperado; caminho ilegivel conta como aberto.
$exe = 'C:\Users\x\AppData\Local\Programs\orca\Orca.exe'
Assert-Verdade (Test-OrcaNaLista @([pscustomobject]@{ Name = 'Orca'; Path = $exe }) $exe) 'Orca aberto'
Assert-Verdade (Test-OrcaNaLista @([pscustomobject]@{ Name = 'Orca'; Path = $exe.ToUpperInvariant() }) $exe) 'Caminho sem caixa'
Assert-Verdade (Test-OrcaNaLista @([pscustomobject]@{ Name = 'Orca'; Path = $null }) $exe) 'Caminho ilegivel = aberto'
Assert-Verdade (-not (Test-OrcaNaLista @([pscustomobject]@{ Name = 'Orca'; Path = 'D:\outro\Orca.exe' }) $exe)) 'Outro Orca.exe'
Assert-Verdade (-not (Test-OrcaNaLista @() $exe)) 'Sem processos'
Assert-Verdade (-not (Test-OrcaNaLista @([pscustomobject]@{ Name = 'notepad'; Path = $exe }) $exe)) 'Outro nome'

# Gateway rodando: python do runtime Hermes com hermes_cli.main gateway run.
$hh = 'C:\Users\x\AppData\Local\hermes'
$py = "$hh\hermes-agent\venv\Scripts\python.exe"
$procs = @(
    [pscustomobject]@{ Name = 'python.exe'; ProcessId = 1; ExecutablePath = $py; CommandLine = "`"$py`" -m hermes_cli.main gateway run --replace" },
    [pscustomobject]@{ Name = 'pythonw.exe'; ProcessId = 2; ExecutablePath = $py; CommandLine = "`"$py`" -m hermes_cli.main chat" },
    [pscustomobject]@{ Name = 'python.exe'; ProcessId = 3; ExecutablePath = 'C:\Python312\python.exe'; CommandLine = 'python -m hermes_cli.main gateway run' },
    [pscustomobject]@{ Name = 'node.exe'; ProcessId = 4; ExecutablePath = $py; CommandLine = 'hermes_cli.main gateway run' }
)
$g = @(Select-Gateways $procs $hh)
Assert-Verdade ($g.Count -eq 1 -and $g[0].ProcessId -eq 1) "Gateway detectado: $($g.Count)"
Assert-Verdade (@(Select-Gateways @() $hh).Count -eq 0) 'Sem gateway'

# Marcadores dos patches.
$marc = [ordered]@{ 'a.py' = @('_orca_local_gate_enabled', 'orca_runtime_gate'); 'b.py' = @('lineageComplete') }
$ok = @{ 'a.py' = 'if _orca_local_gate_enabled: from agent.orca_runtime_gate import x'; 'b.py' = '"lineageComplete": True' }
Assert-Verdade (@(Get-MarcadoresFaltando $ok $marc).Count -eq 0) 'Todos presentes'
$f = @(Get-MarcadoresFaltando @{ 'a.py' = 'orca_runtime_gate'; 'b.py' = $null } $marc)
Assert-Verdade ($f.Count -eq 2 -and $f[0].marcador -eq '_orca_local_gate_enabled' -and $f[1].marcador -eq '(arquivo ausente)') 'Faltando detectado'
Assert-Verdade ($script:MarcadoresOrca.Count -eq 7) 'Sete arquivos com patch'
$m = @(Get-ModulosFaltando @('agent/orca_a.py', 'agent/orca_b.py') @('agent\ORCA_A.py'))
Assert-Verdade ($m.Count -eq 1 -and $m[0] -eq 'agent/orca_b.py') 'Modulo faltando'

# Registro de pausa: identidades e PIDs mortos.
$claim = @'
{"claimer":{"ct":null,"pid":0},"owner":{"ct":"ct:1797865084.078","pid":81712},
 "token":{"identities":{"38140":"ct:1797865012.221","85488":"ct:1797864899.942"},"profiles":{"default":38140},
  "resume_needed":true,"stop_requested":["38140","85488"],"stop_sent":["38140"],"stopper_pid":81712,"unmapped_pids":[]}}
'@ | ConvertFrom-Json
$ids = @(Get-ClaimIdentidades $claim)
Assert-Verdade ((@($ids | ForEach-Object { $_.pid }) -join ',') -eq '38140,81712,85488') "Identidades: $(@($ids | ForEach-Object { $_.pid }) -join ',')"
Assert-Verdade (($ids | Where-Object { $_.pid -eq 38140 }).ct -eq 'ct:1797865012.221') 'ct da identidade'
$d = Get-ClaimDecisao -Registro $claim -Inicios @{} -UpdateConcluido $true
Assert-Verdade ($d.remover) 'PIDs mortos e update concluido: remove'
Assert-Verdade (-not (Get-ClaimDecisao -Registro $claim -Inicios @{} -UpdateConcluido $false).remover) 'Update nao concluido: mantem'
$d = Get-ClaimDecisao -Registro $claim -Inicios @{ 81712 = 1797865084.5 } -UpdateConcluido $true
Assert-Verdade (-not $d.remover -and $d.vivos -contains 81712) 'Dono vivo: mantem'
Assert-Verdade ((Get-ClaimDecisao -Registro $claim -Inicios @{ 81712 = 1797999999.0 } -UpdateConcluido $true).remover) 'PID reutilizado conta como morto'
Assert-Verdade (-not (Get-ClaimDecisao -Registro $claim -Inicios @{ 81712 = -1.0 } -UpdateConcluido $true).remover) 'Inicio ilegivel conta como vivo'
Assert-Verdade (Test-IdentidadeViva -Ct $null -InicioEpoch 5.0) 'Sem ct e PID existe: vivo'
Assert-Verdade (-not (Test-IdentidadeViva -Ct 'ct:10.0' -InicioEpoch $null)) 'PID inexistente: morto'
$nomes = @('.hermes-update-paused-gateways.lock', '.hermes-update-paused-gateways.retired', '.hermes-update-paused-gateways.e0d2.json', '.hermes-update-paused-gateways.e0d2.json.50540.86de.claim', 'outro.claim')
Assert-Verdade ((@(Select-ArquivosPausa $nomes) -join '|') -eq '.hermes-update-paused-gateways.e0d2.json|.hermes-update-paused-gateways.e0d2.json.50540.86de.claim') 'Nunca seleciona .lock nem .retired'
Assert-Verdade (@(Get-PlanoReparo -Backup 'B' -HermesCli 'H' -Repo 'R').Count -eq 6) 'Plano'
Assert-Verdade ((ConvertTo-ArgLinha @('a', 'b c', 'd"e')) -eq 'a "b c" "d\"e"') 'Aspas dos argumentos'

# Arquivo ASCII e sem BOM.
$bytes = [IO.File]::ReadAllBytes($scriptPath)
Assert-Verdade (-not ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)) 'Script sem BOM'
Assert-Verdade (-not ($bytes | Where-Object { $_ -gt 127 })) 'Script ASCII'

# Integracao com git em pasta temporaria: backup, "update" que perde os patches, reaplicacao 3-way.
$tmp = Join-Path ([IO.Path]::GetTempPath()) ('reparo-test-' + [guid]::NewGuid().ToString('N'))
$HermesHome = $tmp
$script:Repo = Join-Path $tmp 'hermes-agent'
$script:Raiz = Join-Path $tmp 'orq'
$script:MarcadoresOrca = [ordered]@{ 'agent/x.py' = @('MARCA_ORCA') }
$script:ModulosOrca = @('agent/orca_runtime_gate.py')
$gitc = @('-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'core.autocrlf=false', '-c', 'commit.gpgsign=false')
try {
    New-Item -ItemType Directory -Path (Join-Path $script:Repo 'agent'), (Join-Path $script:Raiz 'scripts') -Force | Out-Null
    $x = Join-Path $script:Repo 'agent\x.py'
    Invoke-Git @('init', '-q') -Falhar | Out-Null
    [IO.File]::WriteAllText($x, "l1`nl2`nl3`nl4`nl5`nl6`n")
    Invoke-Git @('add', '.') -Falhar | Out-Null
    Invoke-Git ($gitc + @('commit', '-q', '-m', 'base')) -Falhar | Out-Null
    [IO.File]::WriteAllText($x, "l1`nl2 MARCA_ORCA`nl3`nl4`nl5`nl6`n")
    [IO.File]::WriteAllText((Join-Path $script:Repo 'agent\orca_runtime_gate.py'), "x = 1`n")
    Write-SemBom (Join-Path $tmp '.hermes-update-paused-gateways.k.json.1.n.claim') '{"owner":{"pid":2147483000,"ct":"ct:1.0"},"token":{"resume_needed":true}}'
    $bk = New-BackupReparo
    $script:LogArquivo = $null
    Assert-Verdade ((Test-Path (Join-Path $bk 'alteracoes.diff')) -and (Get-Item (Join-Path $bk 'alteracoes.diff')).Length -gt 0) 'Diff no backup'
    Assert-Verdade (Test-Path (Join-Path $bk 'nao-rastreados\agent\orca_runtime_gate.py')) 'Modulo no backup'
    Assert-Verdade (@(Get-ChildItem (Join-Path $bk 'pausa') -Filter '*.claim').Count -eq 1) 'Claim no backup'
    Assert-Verdade ((Get-Content (Join-Path $bk 'head.txt') -Raw).Trim() -match '^[0-9a-f]{40}$') 'HEAD no backup'
    $dec = Get-DecisaoArquivoPausa -Arquivo (Join-Path $tmp '.hermes-update-paused-gateways.k.json.1.n.claim') -UpdateConcluido $true
    Assert-Verdade ($dec.remover -and $dec.resume) 'Claim com PID morto removivel'

    # Update simulado: novo commit upstream em outra linha, patch e modulo perdidos.
    Invoke-Git @('checkout', '--', 'agent/x.py') -Falhar | Out-Null
    Remove-Item (Join-Path $script:Repo 'agent\orca_runtime_gate.py')
    [IO.File]::WriteAllText($x, "l1`nl2`nl3`nl4`nl5 upstream`nl6`n")
    Invoke-Git ($gitc + @('commit', '-q', '-am', 'upstream')) -Falhar | Out-Null
    Assert-Verdade (Repair-PatchesOrca -Backup $bk) 'Reaplicou patch e modulo'
    $txt = [IO.File]::ReadAllText($x)
    Assert-Verdade ($txt.Contains('MARCA_ORCA') -and $txt.Contains('l5 upstream')) 'Patch e upstream juntos'
    Assert-Verdade (Test-Path (Join-Path $script:Repo 'agent\orca_runtime_gate.py')) 'Modulo restaurado'
    Assert-Verdade (-not (Invoke-Git @('diff', '--cached', '--name-only')).saida.Trim()) 'Index limpo apos 3-way'
    Assert-Verdade (Repair-PatchesOrca -Backup $bk) 'Segunda execucao idempotente'

    # Conflito: upstream mexe na mesma linha. Para sem reset e deixa o arquivo para revisao.
    Invoke-Git @('checkout', '--', 'agent/x.py') -Falhar | Out-Null
    [IO.File]::WriteAllText($x, "l1`nl2 outra coisa`nl3`nl4`nl5 upstream`nl6`n")
    Invoke-Git ($gitc + @('commit', '-q', '-am', 'conflitante')) -Falhar | Out-Null
    Assert-Verdade (-not (Repair-PatchesOrca -Backup $bk)) 'Conflito retorna falso'
    Assert-Verdade ([IO.File]::ReadAllText($x) -match '<<<<<<< ') 'Marcadores de conflito mantidos (sem reset)'

    # -Restaurar: volta ao HEAD do backup com diff e modulo. Orca e gateway simulados como fechados.
    function Get-OrcaProcessos { return @() }
    function Get-GatewayProcessos { return @() }
    $script:HermesCli = Join-Path $tmp 'bin\hermes.exe'
    Write-SemBom $script:HermesCli ''
    $headBk = (Get-Content (Join-Path $bk 'head.txt') -Raw).Trim()
    Assert-Verdade (-not (Get-RecusaPreflight -EsperaSegundos 0)) 'Preflight liberado com Orca fechado'
    $rc = @(Invoke-Restauro -Backup $bk)[-1]
    Assert-Verdade ($rc -eq 0) "Restauro codigo $rc"
    Assert-Verdade ((Invoke-Git @('rev-parse', 'HEAD')).saida.Trim() -eq $headBk) 'HEAD restaurado'
    Assert-Verdade ([IO.File]::ReadAllText($x).Contains('l2 MARCA_ORCA') -and -not [IO.File]::ReadAllText($x).Contains('upstream')) 'Diff do backup reaplicado'
    Assert-Verdade ((Invoke-Git @('stash', 'list')).saida -match 'pre-restauro') 'Estado anterior guardado no stash'
    function Get-OrcaProcessos { return @([pscustomobject]@{ Name = 'Orca'; Path = $script:OrcaExe }) }
    Assert-Verdade ((Get-RecusaPreflight -EsperaSegundos 0) -match 'Feche o Orca') 'Preflight recusa com Orca aberto'
} finally {
    $script:LogArquivo = $null
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

# -DryRun nao grava nada (HermesHome temporario e vazio).
$dir = Join-Path ([IO.Path]::GetTempPath()) ('reparo-dry-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $dir | Out-Null
try {
    $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $scriptPath -DryRun -HermesHome $dir | Out-String
    Assert-Verdade ($LASTEXITCODE -eq 0) 'DryRun sai com 0'
    Assert-Verdade ($out -match '\[DryRun\] Plano' -and $out -match 'update --yes --no-gateway-restart' -and $out -match 'nao encontrado') "DryRun inesperado: $out"
    Assert-Verdade (@(Get-ChildItem -LiteralPath $dir -Force).Count -eq 0) 'DryRun nao criou arquivos'
} finally { Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue }

"OK: $script:n verificacoes"
