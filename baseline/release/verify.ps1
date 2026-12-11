param(
    [Parameter(Mandatory)][string]$CodingAgentRoot,
    [Parameter(Mandatory)][string]$CodingAgentPython,
    [string]$GatewayRef = 'agent-gateway/v1.0.0',
    [string]$CodingAgentRef = 'agent-gateway/v1.0.0',
    [string]$GatewayPython = 'python',
    [switch]$DemoOnly
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$coding = (Resolve-Path -LiteralPath $CodingAgentRoot).Path
$coder = (Get-Command $CodingAgentPython -ErrorAction Stop).Source
$run = [guid]::NewGuid().ToString('N').Substring(0, 8)
$output = (New-Item -ItemType Directory -Force (Join-Path $root "baseline/.release/$run")).FullName
$source = Join-Path $output 'coding-source'
$saved = @{}
$names = 'AGENT_LAB_DB_PASSWORD','COMPOSE_PROJECT_NAME','BASELINE_GATEWAY_URL','BASELINE_MOCK_URL',
    'BASELINE_OUTPUT_DIR','AGENT_EXTRA_COMPOSE','AGENT_ATOMIC_DISPATCH','AGENT_MODEL_TEST_IMAGE','PYTHONDONTWRITEBYTECODE'
foreach ($name in $names) { $saved[$name] = [Environment]::GetEnvironmentVariable($name, 'Process') }
Push-Location $root

function Invoke-Logged([string]$Exe, [string[]]$Argv, [string]$Log) {
    & $Exe @Argv 2>&1 | Tee-Object -FilePath $Log
    if ($LASTEXITCODE -ne 0) { throw "Command failed, see $Log" }
}

function Stop-Lab([string[]]$Compose) {
    docker compose @Compose stop
    if ($LASTEXITCODE -ne 0) { throw 'Failed to stop the isolated test project' }
}

try {
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $password = & $GatewayPython -c 'import secrets; print(secrets.token_hex(24))'
    if ($LASTEXITCODE -ne 0 -or $password -notmatch '^[0-9a-f]{48}$') { throw 'Lab database credential generation failed' }
    $env:AGENT_LAB_DB_PASSWORD = $password
    Remove-Variable password

    git -c "safe.directory=$($coding.Replace('\','/'))" -C $coding archive --format=zip $CodingAgentRef -o (Join-Path $output 'coding-source.zip')
    if ($LASTEXITCODE -ne 0) { throw 'Coding-Agent source export failed' }
    Expand-Archive -LiteralPath (Join-Path $output 'coding-source.zip') -DestinationPath $source

    & ./baseline/phase4/build_images.ps1 -Ref $GatewayRef 2>&1 | Tee-Object -FilePath (Join-Path $output 'build.log')
    if ($LASTEXITCODE -ne 0) { throw 'Gateway source image build or Go tests failed' }

    $env:BASELINE_GATEWAY_URL = 'http://127.0.0.1:13812'
    $env:BASELINE_MOCK_URL = 'http://127.0.0.1:13813'
    $base = @('-f','baseline/compose.yml','-f','baseline/phase2.compose.yml')
    if (!$DemoOnly) {
        $reg = $base + @('-f','baseline/phase21.compose.yml','-f','baseline/phase31/regression.compose.yml','-f','baseline/phase4/regression.yml')
        $env:COMPOSE_PROJECT_NAME = "agent-release-reg-$run"
        $env:AGENT_EXTRA_COMPOSE = 'baseline/phase21.compose.yml,baseline/phase31/regression.compose.yml,baseline/phase4/regression.yml'
        $env:AGENT_ATOMIC_DISPATCH = '1'
        $env:AGENT_MODEL_TEST_IMAGE = 'llmgateway-phase4-model-test:local'
        $env:BASELINE_OUTPUT_DIR = (New-Item -ItemType Directory (Join-Path $output 'regression')).FullName
        try {
            Invoke-Logged docker (@('compose') + $reg + @('up','-d','--wait','--wait-timeout','90')) (Join-Path $env:BASELINE_OUTPUT_DIR 'setup.log')
            foreach ($test in 'check','check_phase1','check_phase2','check_phase21','phase31/check_commit_boundary') {
                Invoke-Logged $GatewayPython @("baseline/$test.py") (Join-Path $env:BASELINE_OUTPUT_DIR ((Split-Path $test -Leaf) + '.log'))
            }
        } finally {
            Stop-Lab $reg
        }
    }

    $mock = $base + @('-f','baseline/phase4/compose.yml')
    $env:COMPOSE_PROJECT_NAME = "agent-release-demo-$run"
    $env:BASELINE_OUTPUT_DIR = (New-Item -ItemType Directory (Join-Path $output 'demo')).FullName
    try {
        Invoke-Logged docker (@('compose') + $mock + @('up','-d','--wait','--wait-timeout','90')) (Join-Path $env:BASELINE_OUTPUT_DIR 'setup.log')
        Invoke-Logged $GatewayPython @('baseline/check.py') (Join-Path $env:BASELINE_OUTPUT_DIR 'ordinary.log')
        Invoke-Logged $GatewayPython @('baseline/phase4/verify_gateway.py','--agent',$source,'--python',$coder,'--output',$env:BASELINE_OUTPUT_DIR) (Join-Path $env:BASELINE_OUTPUT_DIR 'integration.log')
    } finally {
        Stop-Lab $mock
    }

    if (!$DemoOnly) {
        Push-Location $source
        try {
            Invoke-Logged $coder @('-m','pytest','-q','tests/test_gateway_provider.py','tests/test_coding_budget.py',
                'tests/test_task_execution.py','tests/test_worker_logging.py','--tb=short') (Join-Path $output 'coding-worker.log')
            Invoke-Logged $coder @('-m','pytest','-q','tests/test_provider.py','tests/test_provider_stream.py',
                'tests/test_provider_retry.py','--tb=short') (Join-Path $output 'coding-provider.log')
        } finally {
            Pop-Location
        }
    }
    Write-Output "Release verification passed. Logs saved in $output"
} finally {
    Pop-Location
    foreach ($name in $names) { [Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process') }
}
