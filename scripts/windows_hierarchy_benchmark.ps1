param(
    [ValidateSet("smoke","full")]
    [string]$Mode = "smoke",
    [ValidateSet("hybrid","dense","hybrid_symbol","hybrid_symbol_gated","hybrid_symbol_scoped")]
    [string]$RetrievalMode = "hybrid"
)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$SourceRepo = Join-Path (Get-Location).Path "benchmark\repositories\agent-framework"
$Expected = "47fa59f8e9d7b91e382834b42ecff45e22e2d890"
if (Test-Path (Join-Path $SourceRepo ".git")) {
    $Dirty = @(git -C $SourceRepo status --porcelain)
    if ($LASTEXITCODE -ne 0) { throw "Cannot check frozen source checkout." }
    if ($Dirty.Count -gt 0) { throw "Frozen source checkout has local changes. Preserve them before benchmarking." }
}
$env:LOCAL_CODE_AGENT_SEMANTIC_MODE = $RetrievalMode
$env:LOCAL_CODE_AGENT_SEMANTIC_MODEL = "qwen3-embedding:0.6b"
$env:LOCAL_CODE_AGENT_SEMANTIC_DIMENSIONS = "1024"
$env:LOCAL_CODE_AGENT_COMPRESSION_MODE = "structure_mmr"
$env:LOCAL_CODE_AGENT_PREFETCH = "1"
$env:LOCAL_CODE_AGENT_MULTIWINDOW_PREFETCH = "1"
$env:LOCAL_CODE_AGENT_TREE_RETRIEVAL = "1"
$env:LOCAL_CODE_AGENT_CONTEXT_PACKING = "1"
$env:LOCAL_CODE_AGENT_CONTEXT_COMPACTION = "1"
$env:LOCAL_CODE_AGENT_CLAIM_AUDIT = "1"
$env:LOCAL_CODE_AGENT_VERSION_GUARD = "1"
$env:LOCAL_CODE_AGENT_SEMANTIC_KNOWLEDGE = "1"
$env:LOCAL_CODE_AGENT_KNOWLEDGE_FEEDBACK = "1"
$env:LOCAL_CODE_AGENT_SEMANTIC_CITATION_REVIEW = "1"
$env:LOCAL_CODE_AGENT_VERSIONED_INTELLIGENCE = "1"
if (-not $env:LOCAL_CODE_AGENT_T3_MAX_CALLS) { $env:LOCAL_CODE_AGENT_T3_MAX_CALLS = "16" }
$env:LOCAL_CODE_AGENT_EMBEDDING_DB = Join-Path (Get-Location).Path "benchmark\results"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$Py = Join-Path (Get-Location).Path ".venv\Scripts\python.exe"
$Prefix = @()
if (-not (Test-Path $Py)) { $Py = "py"; $Prefix = @("-3") }
& $Py @Prefix -m unittest discover -s tests -p "test_hierarchical_retrieval_context.py" -v
if ($LASTEXITCODE -ne 0) { throw "Hierarchy regression failed; benchmark not started." }
& $Py @Prefix -m unittest discover -s tests -p "test_semantic_embedding.py" -v
if ($LASTEXITCODE -ne 0) { throw "Embedding regression failed; benchmark not started." }

$Commit = (git rev-parse --short HEAD).Trim()
if ($LASTEXITCODE -ne 0) { throw "Cannot determine agent commit." }
$RunId = "windows_hierarchy_" + $RetrievalMode + "_" + $Mode + "_" + $Commit + "_" + (Get-Date -Format "yyyyMMdd_HHmmss")
$Selection = @("--case-id","repo_context_bench_agent_framework_practical_0001")
if ($Mode -eq "full") { $Selection = @("--limit","20") }
$Arguments = @("benchmark/run.py","--suite","repocontextbench","--mode","ai",
               "--agent","semantic_agent.py","--fetch-repos","--repocontextbench-path",$SourceRepo,
               "--model","nemotron-3.5-bolt:e4b","--host","http://127.0.0.1:11434",
               "--num-ctx","2048","--run-id",$RunId,"--max-steps","4","--review-rounds","1",
               "--max-llm-calls","80","--timeout","3600","--llm-timeout","240") + $Selection
Write-Host "Agent commit: $Commit; expected source commit: $Expected"
Write-Host "Retrieval mode: $RetrievalMode; benchmark: $Mode; run ID: $RunId"
& $Py @Prefix @Arguments
$ExitCode = $LASTEXITCODE
$RunDir = Join-Path (Get-Location).Path ("benchmark\results\" + $RunId)
Write-Host "Result directory: $RunDir"
Write-Host "Benchmark exit code: $ExitCode"
foreach ($Name in @("run_config.json","summary.json")) {
    $File = Join-Path $RunDir $Name
    if (Test-Path $File) { Get-Content $File -Raw -Encoding UTF8 }
}
if (Test-Path $RunDir) {
    Get-ChildItem $RunDir -Recurse -Filter "stderr.txt" | Where-Object { $_.Length -gt 0 } | ForEach-Object {
        Write-Host $_.FullName
        Get-Content $_.FullName -Tail 10 -Encoding UTF8
    }
}
if ($ExitCode -ne 0) { throw "Benchmark incomplete. See saved machine records in $RunDir." }
