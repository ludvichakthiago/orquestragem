# Uso: .\relatorio.ps1 -RunId run_e9e583725453
# Somente metadados locais. Um contador nulo indica que o Orca nao o informou.
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^run_[a-zA-Z0-9_-]{1,100}$')]
    [string]$RunId
)
$ErrorActionPreference = 'Stop'

function Get-OrcaMetadata {
    param([string[]]$Arguments)
    try {
        $raw = & orca orchestration @Arguments --environment local --json --full 2>$null
        if ($LASTEXITCODE -ne 0) { throw }
        $reply = $raw | ConvertFrom-Json
        if (-not $reply.ok) { throw }
        return $reply.result
    } catch {
        throw 'Falha na consulta local. Confira o ID e se o Orca esta aberto.'
    }
}

function Get-OrcaCounter($Value) {
    if (($Value -is [long] -or $Value -is [int]) -and $Value -ge 0) { return $Value }
    return $null
}

$run = Get-OrcaMetadata -Arguments @('run-show','--id',$RunId)
if ($run.run.id -cne $RunId) { throw 'Run nao encontrada.' }
$states = @('ready','starting','running','queued','working','failed','succeeded',
    'cancelled','canceled','stopped','abandoned','outcome_unknown','unsupervised','blocked')
$workers = @{}
$cursor = $null
$seen = @{}
do {
    $query = @('worker-list','--run',$RunId,'--limit','100')
    if ($cursor) { $query += @('--cursor',$cursor) }
    $page = Get-OrcaMetadata -Arguments $query
    if ($page.scope.run -cne $RunId) { throw 'Escopo inesperado.' }
    foreach ($worker in $page.workers) {
        if ($worker.runId -cne $RunId -or $worker.dispatchId -notmatch '^ctx_[a-f0-9]+$') {
            throw 'Registro inesperado do Orca.'
        }
        $usage = $worker.projection.usage
        if ($null -eq $usage) { $usage = $worker.usage }
        $workers[$worker.dispatchId] = [pscustomobject]@{
            dispatchId = $worker.dispatchId
            startupFailed = ($worker.workerState -eq 'failed' -and $worker.projection.stage.detail -eq 'dispatch_input')
            state = if ($worker.workerState -cin $states) { $worker.workerState } else { 'unknown' }
            released = $worker.terminalState -eq 'released'
            inputTokens = Get-OrcaCounter $usage.inputTokens
            outputTokens = Get-OrcaCounter $usage.outputTokens
            totalTokens = Get-OrcaCounter $usage.totalTokens
        }
    }
    $cursor = $page.page.nextCursor
    if ($page.page.hasMore -and (-not $cursor -or $seen[$cursor])) { throw 'Paginacao incompleta.' }
    if ($cursor) { $seen[$cursor] = $true }
} while ($page.page.hasMore)

$rows = @($workers.Values | Sort-Object dispatchId)
[pscustomobject]@{
    runId = $RunId
    workers = $rows.Count
    succeeded = @($rows | Where-Object state -eq 'succeeded').Count
    failed = @($rows | Where-Object state -eq 'failed').Count
    dispatches = $rows
} | ConvertTo-Json -Depth 4
