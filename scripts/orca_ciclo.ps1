# Guardiao do ciclo de vida da Orquestragem atrelado ao Orca.exe.
#   -Start  sobe painel, monitor de VRAM e aquece o WSL, somente com o Orca aberto.
#   -Watch  loop leve: detecta o fechamento do Orca (debounce) e executa -Stop;
#           com o Orca aberto reinicia painel/monitor/keepalive ausentes (backoff) e o WSL se Stopped.
#   -Stop   encerra SO o que este guardiao iniciou (PIDs em ciclo.json),
#           descarrega modelos do Ollama e faz wsl.exe -t Ubuntu-24.04.
#   -DryRun so imprime o que faria. Sem nenhum modo, apenas define funcoes (testes).
# Arquivo ASCII e sem BOM de proposito (PowerShell 5.1 le sem BOM como ANSI).
param(
    [switch] $Start,
    [switch] $Watch,
    [switch] $Stop,
    [switch] $DryRun,
    [int] $DebounceSegundos = 20,
    [int] $IntervaloSegundos = 5,
    [int] $MaxIteracoes = 0,
    [string] $Distro = 'Ubuntu-24.04',
    [string] $EstadoDir = (Join-Path $env:LOCALAPPDATA 'hermes\state\orquestragem')
)

$script:OrcaExe = Join-Path $env:LOCALAPPDATA 'Programs\orca\Orca.exe'
$script:Raiz = Split-Path -Parent $PSScriptRoot
$script:Python = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
$script:MonitorPs1 = Join-Path $env:LOCALAPPDATA 'hermes\tools\gestor-vram\hermes-vram.ps1'

# ---------- Logica pura (sem efeitos colaterais) ----------

# Decide a proxima acao. Retorna @{acao; motivo}.
# acao: Nada | Subir | AguardarDebounce | AdiarTarefaMotor | Parar
function Get-CicloAcao {
    param(
        [bool] $OrcaAberto,
        $FechadoDesde,              # [datetime] ou $null: quando o Orca foi visto fechado
        [datetime] $Agora,
        [int] $DebounceSegundos = 20,
        [int[]] $Pids = @(),        # PIDs registrados em ciclo.json (vivos)
        [bool] $TarefaMotorRodando = $false,
        [bool] $Ativo = $false      # ciclo ja subido (mesmo sem PIDs proprios)
    )
    $temAlgo = (@($Pids).Count -gt 0) -or $Ativo
    if ($OrcaAberto) {
        if ($temAlgo) { return @{ acao = 'Nada'; motivo = 'orca aberto e ciclo ativo' } }
        return @{ acao = 'Subir'; motivo = 'orca aberto e ciclo parado' }
    }
    if (-not $temAlgo) { return @{ acao = 'Nada'; motivo = 'orca fechado e nada registrado' } }
    if ($null -eq $FechadoDesde) { return @{ acao = 'AguardarDebounce'; motivo = 'fechamento recem detectado' } }
    if (($Agora - [datetime]$FechadoDesde).TotalSeconds -lt $DebounceSegundos) {
        return @{ acao = 'AguardarDebounce'; motivo = 'orca pode estar reiniciando' }
    }
    if ($TarefaMotorRodando) { return @{ acao = 'AdiarTarefaMotor'; motivo = 'tarefa do motor em execucao: nao encerrar sem aviso' } }
    return @{ acao = 'Parar'; motivo = 'orca fechado alem do debounce' }
}

# Atualiza o instante de fechamento: $null com Orca aberto; mantem o primeiro instante fechado.
function Get-FechadoDesde {
    param([bool] $OrcaAberto, $FechadoDesdeAtual, [datetime] $Agora)
    if ($OrcaAberto) { return $null }
    if ($null -eq $FechadoDesdeAtual) { return $Agora }
    return $FechadoDesdeAtual
}

# Um PID so e nosso se processo, nome e inicio batem com o registrado.
function Test-PidConfere {
    param($Registro, $Processo)
    if ($null -eq $Registro -or $null -eq $Processo) { return $false }
    if ($Processo.Name -ne $Registro.nome) { return $false }
    if ($Registro.inicio -and $Processo.Inicio -ne $Registro.inicio) { return $false }
    return $true
}

# Decide se um componente deve ser reiniciado: so se nao saudavel, fora do backoff
# e abaixo do limite de tentativas. Retorna @{reiniciar; motivo}.
function Get-ReinicioDecisao {
    param(
        [bool] $Saudavel,
        $UltimaTentativa,           # [datetime] ou $null
        [datetime] $Agora,
        [int] $Tentativas = 0,
        [int] $BackoffSegundos = 45,
        [int] $MaxTentativas = 10
    )
    if ($Saudavel) { return @{ reiniciar = $false; motivo = 'saudavel' } }
    if ($Tentativas -ge $MaxTentativas) { return @{ reiniciar = $false; motivo = 'limite de tentativas atingido' } }
    if ($null -ne $UltimaTentativa -and ($Agora - [datetime]$UltimaTentativa).TotalSeconds -lt $BackoffSegundos) {
        return @{ reiniciar = $false; motivo = 'aguardando backoff' }
    }
    return @{ reiniciar = $true; motivo = 'ausente' }
}

# Interpreta a saida de "wsl.exe -l -v": $true se a distro esta Stopped.
function Test-DistroParadaTexto {
    param([string] $Texto, [string] $Nome)
    foreach ($l in (($Texto -replace "`0", '') -split "`r?`n")) {
        $c = @(($l -replace '^\s*\*?\s*', '') -split '\s+' | Where-Object { $_ })
        if ($c.Count -ge 2 -and $c[0] -eq $Nome) { return ($c[1] -eq 'Stopped') }
    }
    return $false
}

# Linha de comando do cliente que mantem a distro ligada enquanto o Orca esta aberto
# (equivalente a acao da tarefa HermesLocalWSLKeepAlive, que fica desabilitada).
function Get-KeepAliveArgs {
    param([string] $Nome)
    return @('-d', $Nome, '-u', 'root', '--', 'sleep', 'infinity')
}

function Test-KeepAliveLinha {
    param([string] $Linha, [string] $Nome)
    if (-not $Linha) { return $false }
    return ($Linha -match ('(?i)wsl(\.exe)?"?\s+-d\s+' + [regex]::Escape($Nome) + '\s+-u\s+root\s+--\s+sleep\s+infinity\s*$'))
}

# wsl.exe relanca a si mesmo com a mesma linha: conta so as raizes (pai nao e keepalive).
function Select-KeepAliveRaizes {
    param($Processos, [string] $Nome)
    $ka = @($Processos | Where-Object { Test-KeepAliveLinha -Linha $_.CommandLine -Nome $Nome })
    $ids = @($ka | ForEach-Object { [int]$_.ProcessId })
    return @($ka | Where-Object { $ids -notcontains [int]$_.ParentProcessId })
}

function ConvertTo-CicloJson {
    param([hashtable] $Estado)
    return ($Estado | ConvertTo-Json -Depth 5)
}

# ---------- Efeitos colaterais ----------

function Write-Sem-Bom {
    param([string] $Caminho, [string] $Texto)
    $dir = Split-Path -Parent $Caminho
    if (!(Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    [IO.File]::WriteAllText($Caminho, $Texto, (New-Object Text.UTF8Encoding($false)))
}

function Test-OrcaAberto {
    foreach ($p in @(Get-Process -Name Orca -ErrorAction SilentlyContinue)) {
        if ($p.Path -eq $script:OrcaExe) { return $true }
    }
    return $false
}

# Heuristica: processo python do motor da fabrica em execucao.
function Test-TarefaMotorRodando {
    $achou = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'fabrica(-motor|_admin)?\.py' -and $_.CommandLine -match 'orquestragem' }
    return [bool]$achou
}

function Read-Ciclo {
    $f = Join-Path $EstadoDir 'ciclo.json'
    if (!(Test-Path -LiteralPath $f)) { return @{ processos = @() } }
    try { $j = Get-Content -LiteralPath $f -Raw | ConvertFrom-Json } catch { return @{ processos = @() } }
    return @{ processos = @($j.processos); ativo = [bool]$j.ativo }
}

function Get-ProcessoInfo {
    param([int] $ProcessId)
    $p = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if (!$p) { return $null }
    return @{ Name = $p.Name; Inicio = $p.StartTime.ToUniversalTime().ToString('o') }
}

# PIDs registrados que ainda sao realmente os nossos.
function Get-PidsVivos {
    $vivos = @()
    foreach ($r in (Read-Ciclo).processos) {
        if (Test-PidConfere -Registro $r -Processo (Get-ProcessoInfo -ProcessId ([int]$r.pid))) { $vivos += [int]$r.pid }
    }
    return $vivos
}

function Save-Ciclo {
    param($Processos, [bool] $Ativo = $false)
    $obj = @{ ativo = $Ativo; iniciadoEm = (Get-Date).ToString('o'); orca = $script:OrcaExe; processos = @($Processos) }
    Write-Sem-Bom -Caminho (Join-Path $EstadoDir 'ciclo.json') -Texto (ConvertTo-CicloJson $obj)
}

function Invoke-CicloStart {
    if (-not (Test-OrcaAberto)) { Write-Host 'Orca fechado: nada a subir.'; return }
    $lista = @()
    $painelJa = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'dashboard[\\/]painel_local\.py' }
    $monitorJa = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'hermes-vram\.ps1' }
    if ($painelJa) { Write-Host 'Painel ja rodando: reaproveitado (sera encerrado quando o Orca fechar).' }
    elseif ($DryRun) { Write-Host "[DryRun] iniciaria painel: $script:Python -I -B dashboard/painel_local.py" }
    else {
        $p = Start-Process -FilePath $script:Python -ArgumentList @('-I', '-B', 'dashboard/painel_local.py') -WorkingDirectory $script:Raiz -WindowStyle Hidden -PassThru
        $lista += @{ nome = 'python'; pid = $p.Id; inicio = $p.StartTime.ToUniversalTime().ToString('o'); papel = 'painel' }
    }
    if ($monitorJa) { Write-Host 'Monitor ja rodando: reaproveitado (sera encerrado quando o Orca fechar).' }
    elseif ($DryRun) { Write-Host "[DryRun] iniciaria monitor: powershell -File $script:MonitorPs1" }
    else {
        $p = Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', $script:MonitorPs1) -WindowStyle Hidden -PassThru
        $lista += @{ nome = 'powershell'; pid = $p.Id; inicio = $p.StartTime.ToUniversalTime().ToString('o'); papel = 'monitor' }
    }
    if ($DryRun) { Write-Host "[DryRun] manteria a distro ligada: wsl.exe $((Get-KeepAliveArgs $Distro) -join ' ')" }
    elseif (@(Get-KeepAliveRaizes).Count -eq 0) { $lista += Start-KeepAlive }
    if ($DryRun) { Write-Host "[DryRun] aqueceria WSL: wsl.exe -d $Distro -u root -- systemctl start ollama" }
    else { Start-Process -FilePath (Join-Path $env:WINDIR 'System32\wsl.exe') -ArgumentList @('-d', $Distro, '-u', 'root', '--', 'systemctl', 'start', 'ollama') -WindowStyle Hidden | Out-Null }
    # Marca o ciclo como ativo mesmo sem PIDs proprios: evita subir de novo a cada volta
    # e garante o -Stop quando o Orca fechar.
    if (-not $DryRun) {
        $antigos = @((Read-Ciclo).processos)
        Save-Ciclo -Processos ($antigos + $lista) -Ativo $true
    }
}

function Get-ProcessosFabrica {
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        ($_.Name -eq 'python.exe' -and $_.CommandLine -match 'dashboard[\\/]painel_local\.py') -or
        ($_.Name -eq 'powershell.exe' -and $_.CommandLine -match 'hermes-vram\.ps1') -or
        ($_.Name -eq 'wsl.exe' -and (Test-KeepAliveLinha -Linha $_.CommandLine -Nome $Distro))
    }
}

function Get-KeepAliveRaizes {
    $todos = @(Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" -ErrorAction SilentlyContinue)
    return @(Select-KeepAliveRaizes -Processos $todos -Nome $Distro)
}

function Start-KeepAlive {
    $p = Start-Process -FilePath (Join-Path $env:WINDIR 'System32\wsl.exe') -ArgumentList (Get-KeepAliveArgs $Distro) -WindowStyle Hidden -PassThru
    return @{ nome = 'wsl'; pid = $p.Id; inicio = $p.StartTime.ToUniversalTime().ToString('o'); papel = 'keepalive' }
}

# Saudavel com exatamente um cliente; extras (mesma linha de comando) sao encerrados.
function Test-KeepAliveVivo {
    $r = @(Get-KeepAliveRaizes)
    if ($r.Count -gt 1 -and -not $DryRun) {
        $r | Select-Object -Skip 1 | ForEach-Object { Stop-Process -Id ([int]$_.ProcessId) -Force -ErrorAction SilentlyContinue }
    }
    return ($r.Count -ge 1)
}

function Invoke-CicloStop {
    $regs = @((Read-Ciclo).processos)
    foreach ($r in $regs) {
        $info = Get-ProcessoInfo -ProcessId ([int]$r.pid)
        if (-not (Test-PidConfere -Registro $r -Processo $info)) { Write-Host "PID $($r.pid) ($($r.papel)) ausente ou reutilizado: ignorado."; continue }
        if ($DryRun) { Write-Host "[DryRun] encerraria PID $($r.pid) ($($r.papel))"; continue }
        Stop-Process -Id ([int]$r.pid) -Force -ErrorAction SilentlyContinue
    }
    # Painel e monitor da fabrica iniciados por outro caminho tambem saem.
    foreach ($x in @(Get-ProcessosFabrica)) {
        if ($DryRun) { Write-Host "[DryRun] encerraria PID $($x.ProcessId) (fabrica)"; continue }
        Stop-Process -Id ([int]$x.ProcessId) -Force -ErrorAction SilentlyContinue
    }
    if ($DryRun) {
        Write-Host '[DryRun] descarregaria modelos do Ollama (api/ps + keep_alive=0)'
        Write-Host '[DryRun] encerraria o cliente keepalive do WSL'
        Write-Host "[DryRun] executaria: wsl.exe -t $Distro"
        return
    }
    try {
        $ps = Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/ps' -TimeoutSec 3
        foreach ($m in @($ps.models)) {
            if ($m.name -notmatch '^[A-Za-z0-9._:-]+$') { continue }
            $corpo = @{ model = $m.name; keep_alive = 0; stream = $false } | ConvertTo-Json -Compress
            Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/generate' -Method Post -Body $corpo -ContentType 'application/json' -TimeoutSec 15 | Out-Null
        }
    } catch { Write-Host "Ollama indisponivel para descarregar modelos: $($_.Exception.Message)" }
    & (Join-Path $env:WINDIR 'System32\wsl.exe') -t $Distro
    Save-Ciclo -Processos @() -Ativo $false
}

function Test-PainelVivo {
    $p = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'dashboard[\\/]painel_local\.py' }
    if ($p) { return $true }
    try {
        $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8765/api/health' -UseBasicParsing -TimeoutSec 3
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

function Test-MonitorVivo {
    $m = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'hermes-vram\.ps1' }
    return [bool]$m
}

function Test-WslParado {
    $txt = (& (Join-Path $env:WINDIR 'System32\wsl.exe') -l -v 2>$null | Out-String)
    return (Test-DistroParadaTexto -Texto $txt -Nome $Distro)
}

function Start-Painel {
    $p = Start-Process -FilePath $script:Python -ArgumentList @('-I', '-B', 'dashboard/painel_local.py') -WorkingDirectory $script:Raiz -WindowStyle Hidden -PassThru
    return @{ nome = 'python'; pid = $p.Id; inicio = $p.StartTime.ToUniversalTime().ToString('o'); papel = 'painel' }
}

function Start-Monitor {
    $p = Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', $script:MonitorPs1) -WindowStyle Hidden -PassThru
    return @{ nome = 'powershell'; pid = $p.Id; inicio = $p.StartTime.ToUniversalTime().ToString('o'); papel = 'monitor' }
}

function Start-Wsl {
    Start-Process -FilePath (Join-Path $env:WINDIR 'System32\wsl.exe') -ArgumentList @('-d', $Distro, '-u', 'root', '--', 'systemctl', 'start', 'ollama') -WindowStyle Hidden | Out-Null
}

# Estado de backoff por componente (vive enquanto o -Watch roda).
$script:Saude = @{}
$script:BackoffSegundos = 45
$script:MaxTentativas = 10

# Com o Orca aberto e o ciclo ativo: reinicia so o que estiver ausente, com backoff.
# Nunca para nada (exceto keepalive duplicado); WSL so e iniciado se a distro estiver Stopped.
function Invoke-CicloSaude {
    param([datetime] $Agora = (Get-Date))
    $novos = @()
    $comps = @(
        @{ nome = 'monitor'; teste = { Test-MonitorVivo }; subir = { Start-Monitor } },
        @{ nome = 'painel'; teste = { Test-PainelVivo }; subir = { Start-Painel } },
        @{ nome = 'keepalive'; teste = { Test-KeepAliveVivo }; subir = { Start-KeepAlive } },
        @{ nome = 'wsl'; teste = { -not (Test-WslParado) }; subir = { Start-Wsl; $null } }
    )
    foreach ($c in $comps) {
        $e = $script:Saude[$c.nome]
        if ($null -eq $e) { $e = @{ ultima = $null; tentativas = 0 }; $script:Saude[$c.nome] = $e }
        $ok = [bool](& $c.teste)
        if ($ok) { $e.tentativas = 0; continue }
        $d = Get-ReinicioDecisao -Saudavel $false -UltimaTentativa $e.ultima -Agora $Agora -Tentativas $e.tentativas -BackoffSegundos $script:BackoffSegundos -MaxTentativas $script:MaxTentativas
        if (-not $d.reiniciar) {
            if ($d.motivo -eq 'limite de tentativas atingido' -and -not $e.avisou) { Write-Host "AVISO: $($c.nome) sem reinicio: $($d.motivo) ($($e.tentativas))"; $e.avisou = $true }
            continue
        }
        $e.ultima = $Agora; $e.tentativas++
        Write-Host "$($Agora.ToString('o')) reiniciando $($c.nome) (tentativa $($e.tentativas)/$script:MaxTentativas)"
        if ($DryRun) { continue }
        try { $r = & $c.subir; if ($r) { $novos += $r } } catch { Write-Host "Falha ao reiniciar $($c.nome): $($_.Exception.Message)" }
    }
    if ($novos.Count -gt 0) {
        $antigos = @((Read-Ciclo).processos | Where-Object { Test-PidConfere -Registro $_ -Processo (Get-ProcessoInfo -ProcessId ([int]$_.pid)) })
        Save-Ciclo -Processos ($antigos + $novos) -Ativo $true
    }
    return $novos
}

function Invoke-CicloWatch {
    $mutex = New-Object Threading.Mutex($false, 'Local\OrquestragemCiclo')
    if (-not $mutex.WaitOne(0)) { Write-Host 'Outro -Watch ja esta rodando.'; return }
    try {
        $fechadoDesde = $null; $i = 0; $avisou = $false
        while ($true) {
            $aberto = Test-OrcaAberto
            $agora = Get-Date
            $fechadoDesde = Get-FechadoDesde -OrcaAberto $aberto -FechadoDesdeAtual $fechadoDesde -Agora $agora
            $pids = @(Get-PidsVivos)
            $motor = $false
            if (-not $aberto) { $motor = Test-TarefaMotorRodando }
            $d = Get-CicloAcao -OrcaAberto $aberto -FechadoDesde $fechadoDesde -Agora $agora -DebounceSegundos $DebounceSegundos -Pids $pids -TarefaMotorRodando $motor -Ativo ([bool](Read-Ciclo).ativo)
            switch ($d.acao) {
                'Subir' { Invoke-CicloStart }
                'Nada' { if ($aberto) { Invoke-CicloSaude -Agora $agora | Out-Null } }
                'Parar' { Invoke-CicloStop; $fechadoDesde = $null; $avisou = $false }
                'AdiarTarefaMotor' { if (-not $avisou) { Write-Host "AVISO: $($d.motivo)"; $avisou = $true } }
            }
            $i++
            if ($MaxIteracoes -gt 0 -and $i -ge $MaxIteracoes) { break }
            Start-Sleep -Seconds $IntervaloSegundos
        }
    } finally { $mutex.ReleaseMutex() }
}

if ($Start) { Invoke-CicloStart }
elseif ($Stop) { Invoke-CicloStop }
elseif ($Watch) { Invoke-CicloWatch }
