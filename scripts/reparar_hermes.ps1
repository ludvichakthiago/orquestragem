# Reparo do Hermes apos o 'hermes update' interrompido em 21/12/2026.
#   Sem parametros: recusa se o Orca estiver aberto ou se um gateway Hermes seguir vivo apos a espera;
#     faz backup (diff binario, modulos agent/orca_*.py, registros de pausa, HEAD e status),
#     roda 'hermes update --yes --no-gateway-restart' com prazo e log, confere os patches da Orca
#     (reaplica com git apply --3way se faltarem; conflito = para, sem reset destrutivo),
#     remove o registro de pausa obsoleto (PIDs mortos, update concluido) e para qualquer gateway
#     que o update tenha deixado vivo (o guardiao orca_ciclo.ps1 continua dono unico).
#   -DryRun            so imprime o plano e o estado detectado; nao grava nada.
#   -Restaurar <dir>   volta ao HEAD salvo no backup (git checkout), reaplica o diff e os modulos.
# Dot-source (". .\reparar_hermes.ps1") apenas define as funcoes (testes).
# Arquivo ASCII e sem BOM de proposito (PowerShell 5.1 le sem BOM como ANSI).
param(
    [switch] $DryRun,
    [string] $Restaurar,
    [int] $EsperaGatewaySegundos = 60,
    [int] $TimeoutUpdateSegundos = 1800,
    [string] $HermesHome = (Join-Path $env:LOCALAPPDATA 'hermes')
)
$ErrorActionPreference = 'Stop'

$script:Repo = Join-Path $HermesHome 'hermes-agent'
$script:HermesCli = Join-Path $HermesHome 'bin\hermes.exe'
$script:OrcaExe = Join-Path $env:LOCALAPPDATA 'Programs\orca\Orca.exe'
$script:Raiz = Split-Path -Parent $PSScriptRoot
$script:PausaStem = '.hermes-update-paused-gateways'
$script:LogArquivo = $null

# Marcadores que provam cada patch da Orca no checkout do Hermes.
$script:MarcadoresOrca = [ordered]@{
    'acp_adapter/provenance.py'      = @('lineageComplete')
    'agent/agent_runtime_helpers.py' = @('_orca_local_gate_enabled', 'orca_runtime_gate')
    'agent/conversation_loop.py'     = @('_orca_local_gate_enabled', 'orca_runtime_gate', 'orca_attempt_budget')
    'agent/tool_executor.py'         = @('orca_review_and_delegate_local', 'orca_runtime_gate')
    'agent/turn_final_response.py'   = @('final_response = _sg.final_response')
    'agent/turn_stop_gates.py'       = @('_orca_allowed_tools', 'orca_completion_review')
    'gateway/run_turn_runner.py'     = @('_orca_delivery_hold_stream', 'orca_runtime_gate')
}
$script:ModulosOrca = @('agent/orca_attempt_budget.py', 'agent/orca_completion_review.py', 'agent/orca_learning.py', 'agent/orca_runtime_gate.py')

# ---------- Logica pura (sem efeitos colaterais) ----------

# Orca aberto: processo Orca do executavel esperado (caminho ilegivel conta como aberto).
function Test-OrcaNaLista {
    param($Processos, [string] $OrcaExe)
    foreach ($p in @($Processos)) {
        if ($null -eq $p -or [string]$p.Name -ne 'Orca') { continue }
        if (-not $p.Path) { return $true }
        if ([string]::Equals([string]$p.Path, $OrcaExe, [StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

# Mesmo criterio do guardiao: python(w).exe do runtime Hermes com 'hermes_cli.main ... gateway run'.
function Test-LinhaGateway {
    param([string] $Linha, [string] $Exe, [string] $HermesHome)
    if (-not $Linha -or -not $Exe) { return $false }
    if ($HermesHome -and -not $Exe.StartsWith($HermesHome.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) { return $false }
    return ($Linha -match '(?i)hermes_cli\.main\b.*\bgateway\s+run\b')
}

function Select-Gateways {
    param($Processos, [string] $HermesHome)
    return @(@($Processos) | Where-Object {
        $null -ne $_ -and @('python.exe', 'pythonw.exe') -contains ([string]$_.Name).ToLowerInvariant() -and
        (Test-LinhaGateway -Linha $_.CommandLine -Exe $_.ExecutablePath -HermesHome $HermesHome)
    })
}

# Marcadores ausentes. $Conteudos: caminho relativo -> texto ($null se o arquivo nao existe).
function Get-MarcadoresFaltando {
    param([hashtable] $Conteudos, $Marcadores)
    $faltam = @()
    foreach ($arq in $Marcadores.Keys) {
        $texto = $Conteudos[$arq]
        if ($null -eq $texto) { $faltam += [pscustomobject]@{ arquivo = $arq; marcador = '(arquivo ausente)' }; continue }
        foreach ($m in @($Marcadores[$arq])) {
            if (-not $texto.Contains($m)) { $faltam += [pscustomobject]@{ arquivo = $arq; marcador = $m } }
        }
    }
    return $faltam
}

function Get-ModulosFaltando {
    param([string[]] $Esperados, [string[]] $Existentes)
    $e = @($Existentes | Where-Object { $_ } | ForEach-Object { $_.Replace('\', '/').ToLowerInvariant() })
    return @($Esperados | Where-Object { $_ -and $e -notcontains $_.Replace('\', '/').ToLowerInvariant() })
}

# Todas as identidades citadas num registro de pausa: lista de @{pid; ct} (ct pode ser $null).
function Get-ClaimIdentidades {
    param($Registro)
    $mapa = @{}
    $add = {
        param($p, $ct)
        if ($null -eq $p) { return }
        $n = 0
        if (-not [int]::TryParse([string]$p, [ref]$n) -or $n -le 0) { return }
        if (-not $mapa.ContainsKey($n) -or (-not $mapa[$n] -and $ct)) { $mapa[$n] = $ct }
    }
    foreach ($f in @($Registro, $Registro.token)) {
        if ($null -eq $f) { continue }
        foreach ($campo in 'owner', 'claimer') { if ($f.$campo) { & $add $f.$campo.pid $f.$campo.ct } }
        if ($f.identities) { foreach ($pr in $f.identities.PSObject.Properties) { & $add $pr.Name $pr.Value } }
        & $add $f.stopper_pid $null
        if ($f.profiles) { foreach ($pr in $f.profiles.PSObject.Properties) { & $add $pr.Value $null } }
        foreach ($campo in 'stop_requested', 'stop_sent', 'unmapped_pids') { foreach ($v in @($f.$campo)) { & $add $v $null } }
    }
    return @($mapa.Keys | Sort-Object | ForEach-Object { [pscustomobject]@{ pid = $_; ct = $mapa[$_] } })
}

# Uma identidade so e viva se o PID existe e (com ct) o inicio do processo bate (+-1 s).
# $InicioEpoch: segundos Unix do inicio do processo com esse PID, $null se nao existe, negativo se ilegivel.
function Test-IdentidadeViva {
    param($Ct, $InicioEpoch)
    if ($null -eq $InicioEpoch) { return $false }
    if (-not $Ct -or [double]$InicioEpoch -lt 0) { return $true }   # sem prova de que e outro processo: vivo
    $s = 0.0
    if (-not [double]::TryParse(([string]$Ct -replace '^ct:', ''), [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$s)) { return $true }
    return ([math]::Abs([double]$InicioEpoch - $s) -le 1.0)
}

# Decide se um registro de pausa pode ser removido. $Inicios: pid -> epoch (ausente = morto).
function Get-ClaimDecisao {
    param($Registro, [hashtable] $Inicios, [bool] $UpdateConcluido)
    $vivos = @()
    foreach ($i in @(Get-ClaimIdentidades $Registro)) {
        if (Test-IdentidadeViva -Ct $i.ct -InicioEpoch $Inicios[[int]$i.pid]) { $vivos += [int]$i.pid }
    }
    if ($vivos.Count -gt 0) { return @{ remover = $false; vivos = $vivos; motivo = "PIDs vivos: $($vivos -join ', ')" } }
    if (-not $UpdateConcluido) { return @{ remover = $false; vivos = @(); motivo = 'update nao concluido' } }
    return @{ remover = $true; vivos = @(); motivo = 'todos os PIDs mortos e update concluido' }
}

# Arquivos de pausa (nunca o .lock nem a lista .retired).
function Select-ArquivosPausa {
    param([string[]] $Nomes, [string] $Stem = '.hermes-update-paused-gateways')
    return @($Nomes | Where-Object { $_.StartsWith($Stem + '.') -and ($_ -match '\.(json|claim)$') })
}

function Get-PlanoReparo {
    param([string] $Backup, [string] $HermesCli, [string] $Repo)
    return @(
        '1. Recusar se o Orca estiver aberto ou se um gateway Hermes seguir vivo apos a espera.',
        "2. Backup em $Backup : alteracoes.diff (git diff --binary HEAD), nao-rastreados\agent\orca_*.py, pausa\*.claim|*.json, head.txt, status-antes.txt.",
        "3. $HermesCli update --yes --no-gateway-restart (stdin vazio, prazo, log update.*.log no backup).",
        "4. Conferir git status e marcadores da Orca em $Repo ; se faltarem: restaurar modulos e git apply --3way (backup, depois scripts\hermes-*.patch). Conflito: parar sem reset.",
        '5. Remover registro de pausa obsoleto somente com todos os PIDs mortos e update concluido (antes de chamar o CLI de novo, para ele nao retomar gateways).',
        '6. Se algum gateway ficou vivo: hermes gateway stop; depois taskkill /T /F. O guardiao orca_ciclo.ps1 segue dono unico.'
    )
}

# ---------- Efeitos colaterais ----------

function Write-Passo {
    param([string] $Texto)
    Write-Host $Texto
    if ($script:LogArquivo) { [IO.File]::AppendAllText($script:LogArquivo, $Texto + "`r`n", (New-Object Text.UTF8Encoding($false))) }
}

function Write-SemBom {
    param([string] $Caminho, [string] $Texto)
    $dir = Split-Path -Parent $Caminho
    if (!(Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    [IO.File]::WriteAllText($Caminho, $Texto, (New-Object Text.UTF8Encoding($false)))
}

function ConvertTo-ArgLinha {
    param([string[]] $Argumentos)
    return (@($Argumentos | ForEach-Object {
        if ($_ -eq '' -or $_ -match '[\s"]') { '"' + ($_ -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"' } else { $_ }
    }) -join ' ')
}

# Executa um nativo sem passar o stderr pelo PowerShell (5.1 transforma em erro com 'Stop').
function Invoke-Nativo {
    param([string] $Arquivo, [string[]] $Argumentos, [string] $Diretorio = $script:Repo)
    $psi = New-Object Diagnostics.ProcessStartInfo
    $psi.FileName = $Arquivo
    $psi.Arguments = ConvertTo-ArgLinha $Argumentos
    $psi.WorkingDirectory = $Diretorio
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true
    $psi.StandardOutputEncoding = New-Object Text.UTF8Encoding($false)
    $psi.StandardErrorEncoding = New-Object Text.UTF8Encoding($false)
    $p = [Diagnostics.Process]::Start($psi)
    $out = $p.StandardOutput.ReadToEndAsync(); $err = $p.StandardError.ReadToEndAsync()
    $p.WaitForExit()
    return [pscustomobject]@{ codigo = $p.ExitCode; saida = $out.Result; erro = $err.Result }
}

function Invoke-Git {
    param([string[]] $Argumentos, [switch] $Falhar)
    $r = Invoke-Nativo -Arquivo 'git' -Argumentos (@('--no-optional-locks', '-c', 'core.quotepath=false') + $Argumentos)
    if ($Falhar -and $r.codigo -ne 0) { throw "git $($Argumentos -join ' ') falhou ($($r.codigo)): $($r.erro.Trim())" }
    return $r
}

function Get-OrcaProcessos {
    return @(Get-Process -Name Orca -ErrorAction SilentlyContinue | ForEach-Object {
        $caminho = $null; try { $caminho = $_.Path } catch { }
        [pscustomobject]@{ Name = $_.Name; Path = $caminho; Id = $_.Id }
    })
}

function Get-GatewayProcessos {
    $todos = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue)
    return @(Select-Gateways -Processos $todos -HermesHome $HermesHome)
}

function Stop-ArvoreProcesso {
    param([int] $ProcessId)
    Invoke-Nativo -Arquivo (Join-Path $env:WINDIR 'System32\taskkill.exe') -Argumentos @('/PID', [string]$ProcessId, '/T', '/F') -Diretorio $env:WINDIR | Out-Null
}

function Wait-Reparo { param([int] $Segundos) Start-Sleep -Seconds $Segundos }

# Espera ate $Segundos o gateway sair (o guardiao para tudo ao fechar o Orca). $true = nenhum vivo.
function Wait-GatewayParado {
    param([int] $Segundos, [int] $Passo = 5)
    $decorrido = 0
    while ($true) {
        if (@(Get-GatewayProcessos).Count -eq 0) { return $true }
        if ($decorrido -ge $Segundos) { return $false }
        Wait-Reparo $Passo; $decorrido += $Passo
    }
}

# Retorna $null se pode seguir, ou a mensagem de recusa.
function Get-RecusaPreflight {
    param([int] $EsperaSegundos)
    if (Test-OrcaNaLista -Processos (Get-OrcaProcessos) -OrcaExe $script:OrcaExe) {
        return 'O Orca esta aberto. Feche o Orca e aguarde o guardiao (OrquestragemOrcaCiclo) parar painel, gateway e WSL; depois rode este script de novo.'
    }
    if (!(Test-Path -LiteralPath (Join-Path $script:Repo '.git'))) { return "Checkout do Hermes nao encontrado: $script:Repo" }
    if (!(Test-Path -LiteralPath $script:HermesCli)) { return "Hermes CLI ausente: $script:HermesCli" }
    if (-not (Wait-GatewayParado -Segundos $EsperaSegundos)) {
        $pids = @(Get-GatewayProcessos | ForEach-Object { $_.ProcessId }) -join ', '
        return "Gateway Hermes ainda rodando apos $EsperaSegundos s (PID $pids). Aguarde o guardiao terminar ou pare-o manualmente; o reparo nao briga com o dono do gateway."
    }
    return $null
}

function Get-InicioEpoch {
    param([int] $ProcessId)
    $p = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if (!$p) { return $null }
    try { return ([DateTimeOffset]$p.StartTime).ToUnixTimeMilliseconds() / 1000.0 } catch { return -1.0 }   # vivo, inicio ilegivel
}

function Get-ArquivosPausa {
    $nomes = @(Get-ChildItem -LiteralPath $HermesHome -Force -File -ErrorAction SilentlyContinue | ForEach-Object { $_.Name })
    return @(Select-ArquivosPausa -Nomes $nomes -Stem $script:PausaStem | ForEach-Object { Join-Path $HermesHome $_ })
}

function Get-DecisaoArquivoPausa {
    param([string] $Arquivo, [bool] $UpdateConcluido)
    try { $reg = Get-Content -LiteralPath $Arquivo -Raw | ConvertFrom-Json } catch { return @{ remover = $false; motivo = 'ilegivel (mantido)' } }
    $inicios = @{}
    foreach ($i in @(Get-ClaimIdentidades $reg)) { $inicios[[int]$i.pid] = Get-InicioEpoch -ProcessId $i.pid }
    $d = Get-ClaimDecisao -Registro $reg -Inicios $inicios -UpdateConcluido $UpdateConcluido
    $d.resume = [bool]($reg.token.resume_needed -or $reg.resume_needed)
    return $d
}

function Get-Sha256 { param([string] $Caminho) return (Get-FileHash -LiteralPath $Caminho -Algorithm SHA256).Hash.ToLowerInvariant() }

function Get-ConteudosMarcados {
    $c = @{}
    foreach ($arq in $script:MarcadoresOrca.Keys) {
        $f = Join-Path $script:Repo $arq
        $c[$arq] = if (Test-Path -LiteralPath $f) { [IO.File]::ReadAllText($f) } else { $null }
    }
    return $c
}

function Get-ModulosExistentes {
    return @(Get-ChildItem -LiteralPath (Join-Path $script:Repo 'agent') -Filter 'orca_*.py' -File -ErrorAction SilentlyContinue | ForEach-Object { 'agent/' + $_.Name })
}

function New-BackupReparo {
    param([string] $Prefixo = 'reparo')
    $dir = Join-Path $HermesHome ('backups\' + $Prefixo + '-' + (Get-Date).ToString('yyyyMMdd-HHmmss'))
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
    $script:LogArquivo = Join-Path $dir 'reparo.log'
    $head = (Invoke-Git @('rev-parse', 'HEAD') -Falhar).saida.Trim()
    Write-SemBom (Join-Path $dir 'head.txt') $head
    $st = Invoke-Git @('status', '--porcelain=v1', '--branch', '--untracked-files=all') -Falhar
    Write-SemBom (Join-Path $dir 'status-antes.txt') $st.saida
    $diff = Join-Path $dir 'alteracoes.diff'
    Invoke-Git @('diff', '--binary', '--full-index', 'HEAD', "--output=$diff") -Falhar | Out-Null
    $arquivos = [ordered]@{ 'alteracoes.diff' = (Get-Sha256 $diff) }
    foreach ($m in Get-ModulosExistentes) {
        $dest = Join-Path $dir ('nao-rastreados\' + $m.Replace('/', '\'))
        New-Item -ItemType Directory -Path (Split-Path -Parent $dest) -Force | Out-Null
        Copy-Item -LiteralPath (Join-Path $script:Repo $m) -Destination $dest
        $arquivos["nao-rastreados/$m"] = Get-Sha256 $dest
    }
    $pausa = @(Get-ArquivosPausa) + @(Join-Path $HermesHome '.gateway-planned-stop.json' | Where-Object { Test-Path -LiteralPath $_ })
    foreach ($f in $pausa) {
        New-Item -ItemType Directory -Path (Join-Path $dir 'pausa') -Force | Out-Null
        Copy-Item -LiteralPath $f -Destination (Join-Path $dir 'pausa')
        $arquivos['pausa/' + (Split-Path -Leaf $f)] = Get-Sha256 $f
    }
    $man = [ordered]@{ criadoEm = (Get-Date).ToString('o'); repo = $script:Repo; head = $head; arquivos = $arquivos }
    Write-SemBom (Join-Path $dir 'manifesto.json') ($man | ConvertTo-Json -Depth 5)
    Write-Passo "Backup: $dir (HEAD $head, $(@(Get-ModulosExistentes).Count) modulos, $($pausa.Count) arquivos de pausa)"
    return $dir
}

# Roda o CLI do Hermes com stdin vazio e saida em arquivo. Retorna o codigo; -1 se estourou o prazo.
function Invoke-HermesComando {
    param([string[]] $Argumentos, [string] $Rotulo, [string] $LogDir, [int] $TimeoutSegundos, [switch] $MatarNoPrazo)
    $vazio = Join-Path $LogDir 'stdin-vazio.txt'
    if (!(Test-Path -LiteralPath $vazio)) { Write-SemBom $vazio '' }
    $p = Start-Process -FilePath $script:HermesCli -ArgumentList $Argumentos -WorkingDirectory $HermesHome -NoNewWindow -PassThru `
        -RedirectStandardInput $vazio -RedirectStandardOutput (Join-Path $LogDir "$Rotulo.out.log") `
        -RedirectStandardError (Join-Path $LogDir "$Rotulo.err.log")
    $null = $p.Handle   # PS 5.1: sem o handle o ExitCode se perde
    if (-not $p.WaitForExit($TimeoutSegundos * 1000)) {
        if ($MatarNoPrazo) { Stop-ArvoreProcesso $p.Id }
        else { Write-Passo "hermes $($Argumentos -join ' ') passou de $TimeoutSegundos s e segue rodando (PID $($p.Id)); nao foi interrompido." }
        return -1
    }
    return $p.ExitCode
}

function Show-LogFinal {
    param([string] $LogDir, [string] $Rotulo, [int] $Linhas = 15)
    foreach ($s in 'out', 'err') {
        $f = Join-Path $LogDir "$Rotulo.$s.log"
        if ((Test-Path -LiteralPath $f) -and (Get-Item -LiteralPath $f).Length -gt 0) {
            Write-Passo "--- $Rotulo.$s.log (fim) ---"
            Get-Content -LiteralPath $f -Tail $Linhas | ForEach-Object { Write-Passo "  $_" }
        }
    }
}

function Get-ArquivosEmConflito {
    $u = (Invoke-Git @('diff', '--name-only', '--diff-filter=U')).saida
    $lista = @($u -split "`r?`n" | Where-Object { $_ })
    foreach ($arq in $script:MarcadoresOrca.Keys) {
        $f = Join-Path $script:Repo $arq
        if ((Test-Path -LiteralPath $f) -and ([IO.File]::ReadAllText($f) -match '(?m)^<<<<<<< ')) { $lista += $arq }
    }
    return @($lista | Sort-Object -Unique)
}

# Aplica um patch: ja aplicado -> 'ja'; limpo -> 'ok'; via 3-way -> 'ok' ou 'conflito'; sem base -> 'falhou'.
function Invoke-AplicarPatch {
    param([string] $Patch)
    if ((Invoke-Git @('apply', '--reverse', '--check', $Patch)).codigo -eq 0) { return 'ja' }
    if ((Invoke-Git @('apply', '--check', $Patch)).codigo -eq 0) {
        Invoke-Git @('apply', '--whitespace=nowarn', $Patch) -Falhar | Out-Null
        return 'ok'
    }
    $r = Invoke-Git @('apply', '--3way', '--whitespace=nowarn', $Patch)
    if (@(Get-ArquivosEmConflito).Count -gt 0) { return 'conflito' }
    if ($r.codigo -ne 0) { Write-Passo "  git apply --3way recusou: $($r.erro.Trim())"; return 'falhou' }
    Invoke-Git @('reset', '-q', '--') | Out-Null   # 3-way usa o index: so desfaz o stage, arquivos intactos
    return 'ok'
}

function Restore-Modulos {
    param([string] $Backup, [switch] $Sobrescrever)
    $faltam = if ($Sobrescrever) { $script:ModulosOrca } else { Get-ModulosFaltando -Esperados $script:ModulosOrca -Existentes (Get-ModulosExistentes) }
    $extras = @(Get-ChildItem -LiteralPath (Join-Path $Backup 'nao-rastreados\agent') -Filter 'orca_*.py' -File -ErrorAction SilentlyContinue | ForEach-Object { 'agent/' + $_.Name })
    foreach ($m in @(@($faltam) + @($extras | Where-Object { $Sobrescrever -or -not (Test-Path -LiteralPath (Join-Path $script:Repo $_)) }) | Sort-Object -Unique)) {
        $origem = Join-Path $Backup ('nao-rastreados\' + $m.Replace('/', '\'))
        if (!(Test-Path -LiteralPath $origem)) { $origem = Join-Path $script:Raiz ('scripts\' + (Split-Path -Leaf $m)) }
        if (!(Test-Path -LiteralPath $origem)) { Write-Passo "  modulo $m sem copia no backup nem em scripts\"; continue }
        Copy-Item -LiteralPath $origem -Destination (Join-Path $script:Repo $m) -Force
        Write-Passo "  modulo restaurado: $m (de $origem)"
    }
}

# Garante os patches da Orca. Retorna $true se todos os marcadores e modulos estao presentes.
function Repair-PatchesOrca {
    param([string] $Backup)
    Restore-Modulos -Backup $Backup
    $faltam = @(Get-MarcadoresFaltando -Conteudos (Get-ConteudosMarcados) -Marcadores $script:MarcadoresOrca)
    if ($faltam.Count -eq 0) { return $true }
    Write-Passo "Marcadores ausentes: $(@($faltam | ForEach-Object { "$($_.arquivo) [$($_.marcador)]" }) -join '; ')"
    $patches = @(Join-Path $Backup 'alteracoes.diff')
    $atual = Join-Path $script:Raiz 'scripts\hermes-runtime-current.patch'
    if (Test-Path -LiteralPath $atual) { $patches += $atual }
    $patches += @(Get-ChildItem -LiteralPath (Join-Path $script:Raiz 'scripts') -Filter 'hermes-*.patch' -File -ErrorAction SilentlyContinue | Where-Object { $_.FullName -ne $atual } | Sort-Object Name | ForEach-Object { $_.FullName })
    foreach ($p in $patches) {
        if (!(Test-Path -LiteralPath $p) -or (Get-Item -LiteralPath $p).Length -eq 0) { continue }
        $res = Invoke-AplicarPatch $p
        Write-Passo "  git apply $(Split-Path -Leaf $p): $res"
        if ($res -eq 'conflito') {
            Write-Passo "CONFLITO ao reaplicar $p em: $((Get-ArquivosEmConflito) -join ', ')"
            Write-Passo 'Nada foi resetado. Resolva os marcadores <<<<<<< nesses arquivos ou use -Restaurar com o backup.'
            return $false
        }
        $faltam = @(Get-MarcadoresFaltando -Conteudos (Get-ConteudosMarcados) -Marcadores $script:MarcadoresOrca)
        if ($faltam.Count -eq 0) { return $true }
    }
    Write-Passo "Ainda faltam marcadores: $(@($faltam | ForEach-Object { "$($_.arquivo) [$($_.marcador)]" }) -join '; ')"
    return $false
}

function Remove-PausaObsoleta {
    param([bool] $UpdateConcluido)
    if (@(Get-Process -Name hermes, hermes-acp -ErrorAction SilentlyContinue).Count -gt 0) { Write-Passo 'Registro de pausa mantido: ha hermes.exe/hermes-acp.exe rodando.'; return }
    foreach ($f in Get-ArquivosPausa) {
        $d = Get-DecisaoArquivoPausa -Arquivo $f -UpdateConcluido $UpdateConcluido
        if ($d.remover) { Remove-Item -LiteralPath $f -Force; Write-Passo "Registro de pausa removido: $(Split-Path -Leaf $f) ($($d.motivo))" }
        else { Write-Passo "Registro de pausa mantido: $(Split-Path -Leaf $f) ($($d.motivo))" }
    }
}

function Stop-GatewaySobra {
    param([string] $LogDir)
    if (@(Get-GatewayProcessos).Count -eq 0) { Write-Passo 'Nenhum gateway Hermes vivo: o guardiao segue dono unico.'; return }
    Write-Passo 'O update deixou um gateway vivo: hermes gateway stop.'
    $c = Invoke-HermesComando -Argumentos @('gateway', 'stop') -Rotulo 'gateway-stop' -LogDir $LogDir -TimeoutSegundos 30 -MatarNoPrazo
    if ($c -ne 0) { Write-Passo "gateway stop saiu com codigo $c" }
    if (Wait-GatewayParado -Segundos 30) { Write-Passo 'Gateway parado.'; return }
    foreach ($g in @(Get-GatewayProcessos)) {
        Stop-ArvoreProcesso ([int]$g.ProcessId)
        Write-Passo "Gateway PID $($g.ProcessId) encerrado com taskkill."
    }
}

function Invoke-DryRun {
    Write-Host '[DryRun] nada sera gravado nem executado.'
    $orca = Test-OrcaNaLista -Processos (Get-OrcaProcessos) -OrcaExe $script:OrcaExe
    $gws = @(Get-GatewayProcessos)
    Write-Host "[DryRun] Orca aberto: $orca ($script:OrcaExe)"
    Write-Host "[DryRun] Gateways Hermes vivos: $($gws.Count) $(@($gws | ForEach-Object { 'PID ' + $_.ProcessId }) -join ', ')"
    if ($orca) { Write-Host '[DryRun] Execucao real seria RECUSADA: feche o Orca e aguarde o guardiao.' }
    elseif ($gws.Count) { Write-Host "[DryRun] Execucao real esperaria $EsperaGatewaySegundos s pelo fim do gateway e recusaria se seguir vivo." }
    if (Test-Path -LiteralPath (Join-Path $script:Repo '.git')) {
        Write-Host "[DryRun] Repo: $script:Repo HEAD $((Invoke-Git @('rev-parse', 'HEAD')).saida.Trim())"
        $st = (Invoke-Git @('status', '--porcelain=v1', '--untracked-files=all')).saida -split "`r?`n" | Where-Object { $_ }
        Write-Host "[DryRun] git status: $(@($st | Where-Object { $_ -notmatch '^\?\?' }).Count) modificados, $(@($st | Where-Object { $_ -match '^\?\?' }).Count) nao rastreados"
        $faltam = @(Get-MarcadoresFaltando -Conteudos (Get-ConteudosMarcados) -Marcadores $script:MarcadoresOrca)
        $mods = @(Get-ModulosFaltando -Esperados $script:ModulosOrca -Existentes (Get-ModulosExistentes))
        Write-Host "[DryRun] Marcadores da Orca ausentes agora: $($faltam.Count); modulos ausentes: $($mods.Count)"
    } else { Write-Host "[DryRun] Checkout do Hermes nao encontrado: $script:Repo" }
    Write-Host "[DryRun] Hermes CLI: $script:HermesCli (existe: $(Test-Path -LiteralPath $script:HermesCli))"
    foreach ($f in Get-ArquivosPausa) {
        $d = Get-DecisaoArquivoPausa -Arquivo $f -UpdateConcluido $true
        Write-Host "[DryRun] Pausa $(Split-Path -Leaf $f): resume_needed=$($d.resume); removivel apos update concluido: $($d.remover) ($($d.motivo))"
    }
    $bk = Join-Path $HermesHome 'backups\reparo-<data-hora>'
    Write-Host '[DryRun] Plano:'
    Get-PlanoReparo -Backup $bk -HermesCli $script:HermesCli -Repo $script:Repo | ForEach-Object { Write-Host "  $_" }
}

function Invoke-Reparo {
    $recusa = Get-RecusaPreflight -EsperaSegundos $EsperaGatewaySegundos
    if ($recusa) { Write-Host "RECUSADO: $recusa"; return 2 }
    $bk = New-BackupReparo
    Write-Passo "Rodando: hermes update --yes --no-gateway-restart (prazo $TimeoutUpdateSegundos s)"
    $codigo = Invoke-HermesComando -Argumentos @('update', '--yes', '--no-gateway-restart') -Rotulo 'update' -LogDir $bk -TimeoutSegundos $TimeoutUpdateSegundos
    Show-LogFinal -LogDir $bk -Rotulo 'update'
    $concluido = ($codigo -eq 0)
    Write-Passo "hermes update: codigo $codigo"
    $st = Invoke-Git @('status', '--porcelain=v1', '--branch', '--untracked-files=all')
    Write-SemBom (Join-Path $bk 'status-depois.txt') $st.saida
    Write-Passo "HEAD depois: $((Invoke-Git @('rev-parse', 'HEAD')).saida.Trim())"
    $stash = (Invoke-Git @('stash', 'list')).saida.Trim()
    if ($stash) { Write-Passo "git stash list (o update pode ter guardado alteracoes):`r`n$stash" }
    $saida = 0
    if ($codigo -eq -1) {
        Write-Passo 'Update ainda em andamento: verificacao e limpeza adiadas. Rode o script de novo quando ele terminar.'
        return 3
    }
    if (-not (Repair-PatchesOrca -Backup $bk)) { $saida = 4 } else { Write-Passo 'Patches da Orca presentes (marcadores e modulos agent/orca_*.py).' }
    if (-not $concluido) { Write-Passo "Update falhou (codigo $codigo): registro de pausa mantido. Log: $bk"; $saida = [math]::Max($saida, 3) }
    Remove-PausaObsoleta -UpdateConcluido $concluido
    Stop-GatewaySobra -LogDir $bk
    Write-Passo "Backup e logs: $bk"
    return $saida
}

function Invoke-Restauro {
    param([string] $Backup)
    $headF = Join-Path $Backup 'head.txt'
    if (!(Test-Path -LiteralPath $headF)) { Write-Host "Backup invalido (sem head.txt): $Backup"; return 5 }
    $sha = (Get-Content -LiteralPath $headF -Raw).Trim()
    if ($sha -notmatch '^[0-9a-f]{40}$') { Write-Host "head.txt invalido: $sha"; return 5 }
    $recusa = Get-RecusaPreflight -EsperaSegundos $EsperaGatewaySegundos
    if ($recusa) { Write-Host "RECUSADO: $recusa"; return 2 }
    $seg = New-BackupReparo -Prefixo 'pre-restauro'
    Write-Passo "Restaurando $sha de $Backup"
    $conf = @(Get-ArquivosEmConflito)
    if ($conf.Count) {
        foreach ($c in $conf) {
            $dest = Join-Path $seg ('conflitos\' + $c.Replace('/', '\'))
            New-Item -ItemType Directory -Path (Split-Path -Parent $dest) -Force | Out-Null
            Copy-Item -LiteralPath (Join-Path $script:Repo $c) -Destination $dest
        }
        Invoke-Git @('reset', '-q') -Falhar | Out-Null   # so limpa o index em conflito; arquivos intactos e copiados
        Write-Passo "Arquivos em conflito copiados para $seg\conflitos: $($conf -join ', ')"
    }
    $sujo = (Invoke-Git @('status', '--porcelain=v1', '--untracked-files=no')).saida.Trim()
    if ($sujo) {
        Invoke-Git @('stash', 'push', '-m', "reparar_hermes pre-restauro $(Split-Path -Leaf $seg)") -Falhar | Out-Null
        Write-Passo 'Alteracoes atuais guardadas no git stash (e no backup pre-restauro).'
    }
    Invoke-Git @('checkout', '--detach', $sha) -Falhar | Out-Null
    $diff = Join-Path $Backup 'alteracoes.diff'
    if ((Test-Path -LiteralPath $diff) -and (Get-Item -LiteralPath $diff).Length -gt 0) {
        $res = Invoke-AplicarPatch $diff
        Write-Passo "git apply alteracoes.diff: $res"
        if ($res -eq 'conflito' -or $res -eq 'falhou') { Write-Passo "Restauro incompleto; nada foi resetado. Backup do estado anterior: $seg"; return 4 }
    }
    Restore-Modulos -Backup $Backup -Sobrescrever
    $faltam = @(Get-MarcadoresFaltando -Conteudos (Get-ConteudosMarcados) -Marcadores $script:MarcadoresOrca)
    Write-Passo "HEAD: $((Invoke-Git @('rev-parse', 'HEAD')).saida.Trim()); marcadores ausentes: $($faltam.Count)"
    Write-Passo 'Dependencias do venv nao sao revertidas; se o Hermes reclamar, rode hermes doctor.'
    Stop-GatewaySobra -LogDir $seg
    return $(if ($faltam.Count) { 4 } else { 0 })
}

# ---------- Principal ----------
if ($MyInvocation.InvocationName -eq '.') { return }
if ($DryRun) { Invoke-DryRun; exit 0 }
if ($Restaurar) { $r = @(Invoke-Restauro -Backup $Restaurar) } else { $r = @(Invoke-Reparo) }
exit ([int]$r[-1])
