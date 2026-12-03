$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$SourceRepo = Join-Path (Get-Location).Path "benchmark\repositories\agent-framework"
if (-not (Test-Path (Join-Path $SourceRepo ".git"))) { throw "Local benchmark source checkout is missing." }
$Expected = "47fa59f8e9d7b91e382834b42ecff45e22e2d890"
$Head = (git -C $SourceRepo rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or $Head -ne $Expected) { throw "Unexpected source commit: $Head" }
$env:LOCAL_CODE_AGENT_SEMANTIC_MODE = "dense"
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
$env:LOCAL_CODE_AGENT_EMBEDDING_DB = (Join-Path (Get-Location).Path "benchmark\results")
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$Py = Join-Path (Get-Location).Path ".venv\Scripts\python.exe"
$Prefix = @()
if (-not (Test-Path $Py)) { $Py = "py"; $Prefix = @("-3") }
& $Py @Prefix -m unittest discover -s tests -p "test_hierarchical_retrieval_context.py" -v
if ($LASTEXITCODE -ne 0) { throw "New regression tests failed; benchmark not started." }
$RunId = "windows_hierarchy_ctx2048_smoke_" + (Get-Date -Format "yyyyMMdd_HHmmss")
$Arguments = @("benchmark/run.py","--suite","repocontextbench","--agent","semantic_agent.py",
               "--repocontextbench-path",$SourceRepo,"--model","nemotron-3.5-bolt:e4b",
               "--num-ctx","2048","--case-id","repo_context_bench_agent_framework_practical_0001",
               "--run-id",$RunId,"--max-steps","4","--review-rounds","1","--max-llm-calls","80",
               "--timeout","3600","--llm-timeout","240")
Write-Host "Starting one-case smoke test: $RunId"
& $Py @Prefix @Arguments
$ExitCode = $LASTEXITCODE
$RunDir = Join-Path (Get-Location).Path ("benchmark\results\" + $RunId)
Write-Host "Result directory: $RunDir"
Write-Host "Benchmark exit code: $ExitCode"
foreach ($Name in @("run_config.json","summary.json")) {
    $File = Join-Path $RunDir $Name
    if (Test-Path $File) { Get-Content $File -Raw -Encoding UTF8 }
}
$CaseDir = Join-Path $RunDir "repo_context_bench_agent_framework_practical_0001"
$ErrorLog = Join-Path $CaseDir "stderr.txt"
if (Test-Path $ErrorLog) { Get-Content $ErrorLog -Tail 40 -Encoding UTF8 }
if ($ExitCode -ne 0) { throw "Smoke test not complete. See output and $RunDir." }
