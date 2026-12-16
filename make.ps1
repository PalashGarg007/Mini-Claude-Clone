<#
.SYNOPSIS
  Windows PowerShell 5.1 port of the Makefile (Mini Claude Clone).

.DESCRIPTION
  Usage:  .\make.ps1 <target> [NAME=value ...] [-Verbose]
  Same targets as `make`. NAME=value pairs work like make overrides, e.g.
    .\make.ps1 up-aws-sim SIM_INTERRUPT_RATE=0.05 SIM_UNAVAILABLE_RATE=0.02
    .\make.ps1 capacity GATEWAY=http://my-alb.example.com
  .env is loaded for every target, as the Makefile does. Environment changes are
  undone when the script ends, so your PowerShell window is left as it was.

  If Windows refuses to run the script ("running scripts is disabled"), use
    powershell -ExecutionPolicy Bypass -File .\make.ps1 <target>
  or once:  Set-ExecutionPolicy -Scope CurrentUser RemoteSigned ; Unblock-File .\make.ps1

  Not ported: `bench` (needs llama-bench installed on the host). Use WSL for it.
  scripts/run_evidence.sh is ported as scripts\run_evidence.ps1 (needs the W12 baseline gateway).
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)][string]$Target = 'help',
    [Parameter(Position = 1, ValueFromRemainingArguments = $true)][string[]]$Overrides
)

Set-StrictMode -Version 2
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is very slow in 5.1 with the progress bar on

$Root    = $PSScriptRoot
# Works from the project folder or from scripts\ (finds the folder with docker-compose.yml)
if (-not (Test-Path (Join-Path $Root 'docker-compose.yml')) -and (Test-Path (Join-Path (Split-Path $Root -Parent) 'docker-compose.yml'))) {
    $Root = Split-Path $Root -Parent
}
$EnvFile = Join-Path $Root '.env'
$VenvDir = Join-Path $Root '.venv'                       # set in main: VENV=..., the active venv, or .venv
$Py      = Join-Path $VenvDir 'Scripts\python.exe'
$Results = 'results\windows'                           # Windows runs: kept apart from the macOS evidence in results\
$Utf8    = New-Object System.Text.UTF8Encoding $false   # UTF-8 without BOM

# ------------------------------------------------------------------ helpers
function Get-Var([string]$Name, [string]$Default = '') {
    $v = [Environment]::GetEnvironmentVariable($Name, 'Process')
    if ([string]::IsNullOrEmpty($v)) { return $Default } else { return $v }
}

function Set-Var([string]$Name, [string]$Value) {
    [Environment]::SetEnvironmentVariable($Name, $Value, 'Process')
}

# Run a native command; throw if it fails.
function Exec([string]$File, [string[]]$ArgList = @()) {
    & $File @ArgList
    if ($LASTEXITCODE -ne 0) { throw ("'{0} {1}' failed (exit code {2})" -f $File, ($ArgList -join ' '), $LASTEXITCODE) }
}

# Run a native command with stdout+stderr written to one file. Uses Start-Process because
# PowerShell 5.1 turns redirected stderr into errors. Returns the exit code (0 if unknown).
function Exec-ToFile([string]$File, [string[]]$ArgList, [string]$OutFile) {
    $OutFile = [IO.Path]::GetFullPath((Join-Path (Get-Location) $OutFile))
    $errFile = "$OutFile.err"
    $p = Start-Process -FilePath $File -ArgumentList $ArgList -NoNewWindow -Wait -PassThru `
        -RedirectStandardOutput $OutFile -RedirectStandardError $errFile
    if (Test-Path $errFile) { Get-Content $errFile | Add-Content $OutFile; Remove-Item -Force $errFile }
    if ($null -eq $p.ExitCode) { return 0 } else { return $p.ExitCode }
}

# Set environment variables for one block, then put the old values back.
function With-Env([hashtable]$Vars, [scriptblock]$Body) {
    $old = @{}
    foreach ($k in $Vars.Keys) { $old[$k] = [Environment]::GetEnvironmentVariable($k, 'Process'); Set-Var $k ([string]$Vars[$k]) }
    try { & $Body }
    finally { foreach ($k in $old.Keys) { Set-Var $k $old[$k] } }
}

# Write pipeline input to the console and to a UTF-8 file (Tee-Object in 5.1 writes UTF-16).
function Tee-Utf8([string]$Path) {
    begin   { $lines = New-Object System.Collections.Generic.List[string] }
    process { $_; $lines.Add([string]$_) }
    end     { [IO.File]::WriteAllLines((Join-Path (Get-Location) $Path), $lines, $Utf8) }
}

function Import-DotEnv {
    if (-not (Test-Path $EnvFile)) { return }
    foreach ($line in [IO.File]::ReadAllLines($EnvFile)) {
        $l = $line.Trim()
        if ($l -eq '' -or $l.StartsWith('#')) { continue }
        $i = $l.IndexOf('=')
        if ($i -lt 1) { continue }
        $k = $l.Substring(0, $i).Trim()
        $v = $l.Substring($i + 1).Trim()
        if ($v.Length -ge 2 -and (($v[0] -eq '"' -and $v[$v.Length - 1] -eq '"') -or ($v[0] -eq "'" -and $v[$v.Length - 1] -eq "'"))) {
            $v = $v.Substring(1, $v.Length - 2)
        }
        Set-Var $k $v
    }
}

function Get-HostArch {
    $a = [Environment]::GetEnvironmentVariable('PROCESSOR_ARCHITEW6432')
    if (-not $a) { $a = [Environment]::GetEnvironmentVariable('PROCESSOR_ARCHITECTURE') }
    return $a
}

function New-UrlSafeToken([int]$Bytes = 24) {   # same as Python's secrets.token_urlsafe(24)
    $b = New-Object byte[] $Bytes
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    $rng.GetBytes($b); $rng.Dispose()
    return [Convert]::ToBase64String($b).TrimEnd('=').Replace('+', '-').Replace('/', '_')
}

function First-Entry([string]$List) { return ($List.Split(',')[0]) }
function Get-Key     { return (First-Entry (Get-Var 'API_KEYS')).Split(':')[0] }
function Get-OAuth   { $p = (First-Entry (Get-Var 'OAUTH_CLIENTS')).Split(':'); if ($p.Length -lt 2) { return @('', '') }; return @($p[0], $p[1]) }

function Need-Venv {
    if (-not (Test-Path $Py)) { throw "No Python environment at $VenvDir. Run '.\make.ps1 venv' first." }
}

function Need-Artillery {
    $c = Get-Command 'artillery.cmd' -ErrorAction SilentlyContinue
    if (-not $c) { $c = Get-Command 'artillery' -ErrorAction SilentlyContinue }
    if (-not $c) { throw "Artillery not found. Install Node 18+, then: npm i -g artillery" }
    return $c.Source
}

function Compose([string[]]$ArgList) { Exec 'docker' (@('compose') + $ArgList) }

$Profiles = @('--profile', 'search', '--profile', 'monitoring')

function Wait-Ready {
    $gw = Get-Var 'GATEWAY'
    Write-Host -NoNewline 'waiting for the model'
    for ($i = 0; $i -lt 90; $i++) {
        try {
            $r = Invoke-WebRequest "$gw/ready" -UseBasicParsing -TimeoutSec 5
            if ($r.StatusCode -eq 200) { Write-Host ' ready: UI http://localhost:8080'; return }
        } catch { }
        Write-Host -NoNewline '.'
        Start-Sleep -Seconds 2
    }
    Write-Host ' not ready (.\make.ps1 logs)'
    throw 'model did not become ready'
}

# Wait until every llama slot is free again (used between load-test levels).
function Wait-Drain([int]$Slots, [int]$Tries = 60) {
    $gw = Get-Var 'GATEWAY'
    for ($i = 0; $i -lt $Tries; $i++) {
        $free = 0
        try { $free = [int](Invoke-RestMethod "$gw/ready" -TimeoutSec 5).free_slots } catch { }
        if ($free -eq $Slots) { return }
        Start-Sleep -Seconds 2
    }
}

function Run-Artillery([string]$Art, [string]$Config, [string]$OutJson) {
    Push-Location (Join-Path $Root 'load-test')
    try {
        With-Env @{ LLM_API_KEY = (Get-Key) } {
            Exec $Art @('run', '--target', (Get-Var 'GATEWAY'), '--output', "..\$OutJson", $Config)
        }
    } finally { Pop-Location }
}

function Ensure-Results { New-Item -ItemType Directory -Force (Join-Path $Root $Results) | Out-Null }

# ------------------------------------------------------------------ targets
function T-help {
    @(
        @('env',            'create .env with random local keys (once)'),
        @('venv',           'python venv for tests and scripts'),
        @('download-model', 'fetch the GGUF into MODEL_DIR (skips if present)'),
        @('up',             'core stack (llama, gateway, worker, web, DynamoDB Local, SQS)'),
        @('up-all',         'core + OpenSearch + Prometheus/Grafana'),
        @('up-open',        'core stack with /v1/chat open too (keyless course files work)'),
        @('up-aws-sim',     'core stack slowed and made flaky like Fargate; `up` undoes it'),
        @('wait',           'wait until the model is loaded'),
        @('down',           'stop everything (data is in-memory and goes away)'),
        @('logs',           'follow gateway + worker + llama logs'),
        @('ps',             'list containers'),
        @('reindex',        'put chats written while search was off into OpenSearch (after up-all)'),
        @('cdk-synth',      'synthesize the AWS stack (no AWS calls) + template tests'),
        @('preflight',      'all tests + cdk synth + local smoke test, before any deploy'),
        @('smoke-local',    'smoke test against docker compose'),
        @('aws-preflight',  'read-only AWS account checks (uses YOUR credentials)'),
        @('seed',           'upload the GGUF to S3 (MODEL_BUCKET)'),
        @('aws-deploy',     'cdk deploy (~20-25 min first time)'),
        @('aws-smoke',      'smoke test the deployed stack'),
        @('aws-sleep',      'scale llama-server to 0'),
        @('aws-wake',       'scale llama-server back to 1'),
        @('aws-redrive',    'move dead-lettered jobs back to their queues'),
        @('switch',         'runtime switches (NAME=... VALUE=...; no NAME = show)'),
        @('download-small-model', 'fetch Qwen3.5-0.8B (~0.53 GB) for background work'),
        @('up-small',       'everything + the small background model'),
        @('aws-switch',     'runtime switches on AWS (your credentials)'),
        @('aws-destroy',    'delete the stack (the model bucket stays)'),
        @('apikey',         'print the local /v1/chat API key'),
        @('oauth-token',    'print an OAuth2 client-credentials token for /v1/chat'),
        @('token',          'print a dev JWT for user "dev" (for calls to /api)'),
        @('chat',           'quick /v1/chat check with the API key (README "Quick API check")'),
        @('test',           'unit + integration tests (-Verbose, or PYTEST_ARGS="...")'),
        @('capacity',       'measure_throughput.py -> TA Artillery settings'),
        @('loadtest',       'Artillery: containment, collapse, streaming TTFT ramp'),
        @('ttft-ramp',      'only the streaming TTFT ramp (scripts/ttft_ramp.sh)'),
        @('break-A',        'slot exhaustion: collapse test against 1 slot'),
        @('break-B',        'long prompts while short requests run (2nd terminal: loadtest)'),
        @('break-C',        'idle timeout through an ALB-like proxy'),
        @('break-D',        'safety bypass with the secret-in-prompt setup (MODE=...)'),
        @('break-H',        'context overflow'),
        @('break-I',        'llama-server killed mid-stream'),
        @('break-J',        'memory pressure'),
        @('break-K',        'cold-cache stampede after a llama restart')
    ) | ForEach-Object { Write-Host ('  {0,-16} {1}' -f $_[0], $_[1]) -ForegroundColor Cyan }
}

function T-env {
    if (Test-Path $EnvFile) { Write-Host '.env exists'; return }
    $s = [IO.File]::ReadAllText((Join-Path $Root '.env.example')) -replace "`r`n", "`n"
    $s = [regex]::Replace($s, '(?m)^API_KEYS=.*$',       'API_KEYS=' + (New-UrlSafeToken) + ':local-dev')
    $s = [regex]::Replace($s, '(?m)^INTERNAL_TOKEN=.*$', 'INTERNAL_TOKEN=' + (New-UrlSafeToken))
    $s = [regex]::Replace($s, '(?m)^OAUTH_CLIENTS=.*$',  'OAUTH_CLIENTS=loadtest:' + (New-UrlSafeToken))
    if ((Get-HostArch) -ne 'ARM64') {
        $s = $s.TrimEnd("`n") + "`n`n# Windows x86-64: build amd64 images (the defaults are arm64 for Apple Silicon)`nLLAMA_PLATFORM=linux/amd64`nPY_PLATFORM=linux/amd64`n"
    }
    [IO.File]::WriteAllText($EnvFile, $s, $Utf8)   # LF line endings, no BOM
    Write-Host 'wrote .env'
}

function T-venv {
    # An environment that already exists (VENV=..., or the one you have activated) only gets
    # the packages installed. Otherwise a new one is made with PYTHON=<python.exe> or `py -<PYTHON_VERSION>`.
    if (-not (Test-Path $Py)) {
        $exe = Get-Var 'PYTHON'
        $ver = Get-Var 'PYTHON_VERSION' '3.12'
        if ($ver -match '^(\d+\.\d+)\.\d+$') { $ver = $Matches[1] }   # py takes 3.14, not 3.14.7
        if ($exe) {
            Exec $exe @('-m', 'venv', $VenvDir)
        } elseif (Get-Command 'py' -ErrorAction SilentlyContinue) {
            $ErrorActionPreference = 'Continue'   # 5.1 would turn py's stderr into a terminating error
            & py "-$ver" -c "import sys" 2>&1 | Out-Null
            $ErrorActionPreference = 'Stop'
            if ($LASTEXITCODE -ne 0) {
                throw ("Python $ver is not installed. Install it (e.g. 'winget install Python.Python.$ver'), " +
                       "or use another version: .\make.ps1 venv PYTHON_VERSION=3.13  (see 'py -0' for what you have)")
            }
            Exec 'py' @("-$ver", '-m', 'venv', $VenvDir)
        } else {
            Exec 'python' @('-m', 'venv', $VenvDir)
        }
    }
    Exec $Py @('-m', 'pip', 'install', '-q', '--upgrade', 'pip')
    Exec $Py @('-m', 'pip', 'install', '-q', '-r', 'requirements-dev.txt')
    Write-Host "packages installed into $VenvDir"
}


function T-download-model {
    $dir  = Get-Var 'MODEL_DIR'
    $file = Get-Var 'MODEL_FILE'
    $repo = Get-Var 'MODEL_REPO'
    New-Item -ItemType Directory -Force $dir | Out-Null
    $dest = Join-Path $dir $file
    if (Test-Path $dest) { Write-Host "model present: $dest"; return }
    Write-Host "downloading $file (~1.3 GB)"
    $url = "https://huggingface.co/$repo/resolve/main/$file"
    if (Get-Command 'curl.exe' -ErrorAction SilentlyContinue) {
        Exec 'curl.exe' @('-fL', '--retry', '3', '-o', "$dest.part", $url)
    } else {
        Invoke-WebRequest $url -OutFile "$dest.part" -UseBasicParsing
    }
    Move-Item -Force "$dest.part" $dest
}

function T-up       { Compose @('up', '-d', '--build'); Wait-Ready }
function T-wait     { Wait-Ready }
function T-down     { Compose ($Profiles + @('down', '--remove-orphans')) }
function T-logs     { Compose @('logs', '-f', '--tail=50', 'gateway', 'worker', 'llama') }
function T-ps       { Compose ($Profiles + @('ps')) }
function T-reindex  { Compose @('exec', '-T', 'worker', 'python3', 'reindex.py') }

# ------------------------------------------------------------------ AWS (Phase 3): same targets as the Makefile
function Cdk([string[]]$ArgList) {
    # cdk.json points at the macOS venv; on Windows pass this venv's python explicitly
    Push-Location (Join-Path $Root 'cdk')
    try { Exec 'cdk' (@('--app', "`"$Py`" app.py") + $ArgList) } finally { Pop-Location }
}
function Cdk-Ctx { $c = @('-c', ('model_bucket=' + (Get-Var 'MODEL_BUCKET'))); $x = Get-Var 'STACK_ARGS'; if ($x) { $c += $x.Split(' ', [StringSplitOptions]::RemoveEmptyEntries) }; return $c }
function Stack-Out([string]$Name) { return (Get-Content 'results\aws-outputs.json' -Raw | ConvertFrom-Json).Week12ClaudeCloneStack.$Name }
function Need-Bucket { if (-not (Get-Var 'MODEL_BUCKET')) { throw 'set MODEL_BUCKET in .env (see: .\make.ps1 seed)' } }

function T-cdk-synth {
    Need-Venv
    Exec $Py @('-m', 'pytest', '-q', 'cdk/tests', 'tests/test_preflight.py')
    Cdk @('synth', '-q', '-c', ('model_bucket=' + (Get-Var 'MODEL_BUCKET' 'example-models')))
}
function T-preflight {
    Need-Venv
    Exec $Py @('-m', 'pytest', '-q')
    Cdk @('synth', '-q', '-c', ('model_bucket=' + (Get-Var 'MODEL_BUCKET' 'example-models')))
    Exec $Py @('scripts\aws_smoke.py', '--local')
}
function T-smoke-local   { Need-Venv; Exec $Py @('scripts\aws_smoke.py', '--local') }
function T-aws-preflight { Need-Venv; Exec $Py @('scripts\aws_preflight.py', '--bucket', (Get-Var 'MODEL_BUCKET'), '--key', (Get-Var 'MODEL_KEY' 'models/Qwen3.5-2B-Q4_K_M.gguf')) }
function T-seed {
    Need-Venv; Need-Bucket
    $file = Join-Path (Get-Var 'MODEL_DIR' '.\models') (Get-Var 'MODEL_FILE' 'Qwen3.5-2B-Q4_K_M.gguf')
    Exec $Py @('scripts\seed.py', '--file', $file, '--bucket', (Get-Var 'MODEL_BUCKET'), '--key', (Get-Var 'MODEL_KEY' 'models/Qwen3.5-2B-Q4_K_M.gguf'))
}
function T-aws-deploy  { Need-Venv; Need-Bucket; Cdk (@('deploy', '--require-approval', 'never') + (Cdk-Ctx) + @('--outputs-file', '..\results\aws-outputs.json')) }
function T-aws-smoke   { Need-Venv; Exec $Py @('scripts\aws_smoke.py', '--test-user') }
function T-aws-sleep   { Exec 'aws' @('ecs', 'update-service', '--cluster', (Stack-Out 'ClusterName'), '--service', (Stack-Out 'InferenceServiceName'), '--desired-count', '0', '--query', 'service.desiredCount') }
function T-aws-wake    { Exec 'aws' @('ecs', 'update-service', '--cluster', (Stack-Out 'ClusterName'), '--service', (Stack-Out 'InferenceServiceName'), '--desired-count', '1', '--query', 'service.desiredCount') }
function T-download-small-model {
    $dir = Get-Var 'MODEL_DIR' '.\models'; $file = Get-Var 'MODEL_SMALL_FILE' 'Qwen3.5-0.8B-Q4_K_M.gguf'
    $repo = Get-Var 'MODEL_SMALL_REPO' 'unsloth/Qwen3.5-0.8B-GGUF'
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $dest = Join-Path $dir $file
    if (Test-Path $dest) { Write-Host "model present: $dest"; return }
    Write-Host "downloading $file (~0.53 GB)"
    Invoke-WebRequest "https://huggingface.co/$repo/resolve/main/$file" -OutFile "$dest.part" -UseBasicParsing
    Move-Item "$dest.part" $dest
}
function T-up-small {
    $dest = Join-Path (Get-Var 'MODEL_DIR' '.\models') (Get-Var 'MODEL_SMALL_FILE' 'Qwen3.5-0.8B-Q4_K_M.gguf')
    if (-not (Test-Path $dest)) { throw 'run .\make.ps1 download-small-model first' }
    With-Env @{ SEARCH_URL = 'http://opensearch:9200'; BACKGROUND_INFERENCE_URL = 'http://llama-small:8080' } {
        Compose ($Profiles + @('--profile', 'small', 'up', '-d', '--build'))
    }
    Wait-Ready
}
function T-switch {
    $a = @('exec', '-T', 'gateway', 'python3', '-m', 'claude_common.switches')
    if (Get-Var 'NAME') { $a += @('set', (Get-Var 'NAME'), (Get-Var 'VALUE')) } else { $a += 'show' }
    Compose $a
}
function T-aws-switch {
    Need-Venv
    $a = @('-m', 'claude_common.switches', '--table', (Stack-Out 'TableName'))
    if (Get-Var 'NAME') { $a += @('set', (Get-Var 'NAME'), (Get-Var 'VALUE')) } else { $a += 'show' }
    With-Env @{ PYTHONPATH = 'services\common' } { Exec $Py $a }
}
function T-aws-redrive {
    foreach ($q in @('EventsDlqArn', 'TitlesDlqArn')) { Exec 'aws' @('sqs', 'start-message-move-task', '--source-arn', (Stack-Out $q), '--query', 'TaskHandle') }
}
function T-aws-destroy { Need-Venv; Cdk (@('destroy', '--force') + (Cdk-Ctx)) }

function T-up-all {
    With-Env @{ SEARCH_URL = 'http://opensearch:9200' } { Compose ($Profiles + @('up', '-d', '--build')) }
    Wait-Ready
    Write-Host 'Grafana: http://localhost:3000   Prometheus: http://localhost:9090'
}

function T-up-open {
    With-Env @{ V1_AUTH = 'key,oauth,open' } { Compose @('up', '-d', '--build') }
    Wait-Ready
}

function T-up-aws-sim {
    $sim = @{
        LLAMA_CPUS               = Get-Var 'SIM_CPUS' '1.0'
        LLAMA_THREADS            = Get-Var 'SIM_THREADS' '1'
        V1_QUEUE_TIMEOUT_S       = Get-Var 'SIM_V1_QUEUE_TIMEOUT_S' '60'
        SIM_INTERRUPT_RATE       = Get-Var 'SIM_INTERRUPT_RATE' '0'
        SIM_UNAVAILABLE_RATE     = Get-Var 'SIM_UNAVAILABLE_RATE' '0'
        SIM_TOKEN_DELAY_MS       = Get-Var 'SIM_TOKEN_DELAY_MS' '0'
        SIM_FIRST_TOKEN_DELAY_MS = Get-Var 'SIM_FIRST_TOKEN_DELAY_MS' '0'
    }
    With-Env $sim { Compose @('up', '-d', '--build') }
    Wait-Ready
    $cfg = Invoke-RestMethod ((Get-Var 'GATEWAY') + '/debug/config')
    Write-Host ('sim: ' + ($cfg.sim | ConvertTo-Json -Compress))
}

function T-apikey { Write-Output (Get-Key) }

function T-oauth-token {
    Need-Venv
    $o = Get-OAuth
    With-Env @{ LLM_CLIENT_ID = $o[0]; LLM_CLIENT_SECRET = $o[1] } {
        Exec $Py @('scripts\llm_auth.py', (Get-Var 'GATEWAY'))
    }
}

function T-token {
    $r = Invoke-RestMethod ((Get-Var 'GATEWAY') + '/auth/dev-login') -Method Post -ContentType 'application/json' -Body '{"username":"dev"}'
    Write-Output $r.token
}

function T-chat {
    $body = @{ messages = @(@{ role = 'user'; content = 'Explain a load balancer in one sentence.' }); max_tokens = 60 } | ConvertTo-Json -Depth 5
    Invoke-RestMethod ((Get-Var 'GATEWAY') + '/v1/chat') -Method Post -ContentType 'application/json' `
        -Headers @{ 'x-api-key' = (Get-Key) } -Body $body | ConvertTo-Json -Depth 10
}

# .\make.ps1 test            quiet, like `make test`
# .\make.ps1 test -Verbose   one line per test (pytest -v); -v works too
# .\make.ps1 test PYTEST_ARGS="-vv -k gateway -x"   any pytest options you like
function T-test {
    Need-Venv
    $pyArgs = @('-m', 'pytest')
    $extra  = Get-Var 'PYTEST_ARGS'
    if ($extra) { $pyArgs += $extra.Split(' ', [StringSplitOptions]::RemoveEmptyEntries) }
    elseif ($VerbosePreference -ne 'SilentlyContinue') { $pyArgs += '-v' }
    else { $pyArgs += '-q' }
    Exec $Py $pyArgs
}

function T-capacity {
    Need-Venv; Ensure-Results
    With-Env @{ LLM_API_KEY = (Get-Key) } {
        & $Py scripts\measure_throughput.py --url (Get-Var 'GATEWAY') --slots (Get-Var 'LLAMA_PARALLEL' '4') `
            --recommend --json "$Results\capacity.json" | Tee-Utf8 "$Results\capacity.txt"
        if ($LASTEXITCODE -ne 0) { throw "measure_throughput.py failed (exit code $LASTEXITCODE)" }
    }
}

# PowerShell port of scripts/ttft_ramp.sh. LEVELS="1 2 4 8 16", SLOTS=4 can be overridden.
function T-ttft-ramp {
    Need-Venv; Ensure-Results
    $art    = Need-Artillery
    $target = Get-Var 'GATEWAY'
    $slots  = [int](Get-Var 'SLOTS' '4')
    $levels = (Get-Var 'LEVELS' '1 2 4 8 16').Split(' ', [StringSplitOptions]::RemoveEmptyEntries)
    $base   = [IO.File]::ReadAllText((Join-Path $Root 'load-test\chat-ttft.yml'))
    $files  = @()
    foreach ($n in $levels) {
        Write-Host "== $n concurrent users"
        # Same as --overrides in the bash script, but via a temporary config file
        # (PowerShell 5.1 strips the quotes out of JSON arguments).
        $yml = [regex]::Replace($base, 'arrivalCount:\s*\d+', "arrivalCount: $n")
        $tmp = ".ttft-$n.yml"
        [IO.File]::WriteAllText((Join-Path $Root "load-test\$tmp"), $yml, $Utf8)
        Push-Location (Join-Path $Root 'load-test')
        try {
            With-Env @{ LLM_API_KEY = (Get-Key); TARGET = $target } {
                $code = Exec-ToFile $art @('run', '--target', $target, '--output', "..\$Results\ttft-$n.json", $tmp) "..\$Results\ttft-$n.txt"
                if ($code -ne 0) { Write-Host "  artillery exit code $code (see $Results\ttft-$n.txt)" -ForegroundColor Yellow }
            }
        } finally {
            Remove-Item -Force $tmp -ErrorAction SilentlyContinue
            Pop-Location
        }
        $files += "$Results\ttft-$n.json"
        Wait-Drain $slots 60   # let llama-server drain before the next level
    }
    & $Py scripts\summarize_artillery.py @files | Tee-Utf8 "$Results\ttft-ramp.md"
}

function T-loadtest {
    Need-Venv; Ensure-Results
    $art = Need-Artillery
    Run-Artillery $art 'load-test-containment.yml' "$Results\containment.json"
    Start-Sleep -Seconds 20
    Run-Artillery $art 'load-test.yml' "$Results\collapse.json"
    Start-Sleep -Seconds 30
    T-ttft-ramp
    Exec $Py @('scripts\summarize_artillery.py', "$Results\containment.json", "$Results\collapse.json")
}

function T-bench {
    throw "bench needs llama-bench installed on the host (the Makefile runs it outside Docker). Not ported; use WSL or a Mac."
}

# ------------------------------------------------------------------ break scenarios
function T-break-A {
    Need-Venv; Ensure-Results
    $art = Need-Artillery
    With-Env @{ LLAMA_PARALLEL = '1'; LLAMA_CTX = '4096' } { Compose @('up', '-d', 'llama', 'gateway'); Wait-Ready }
    try {
        Run-Artillery $art 'load-test.yml' "$Results\break-A.json"
        Exec $Py @('scripts\summarize_artillery.py', "$Results\break-A.json")
    } finally {
        Compose @('up', '-d', 'llama', 'gateway')   # back to the normal 4 slots
    }
}

function T-break-B {
    Need-Venv
    With-Env @{ LLM_API_KEY = (Get-Key); BASE_URL = (Get-Var 'GATEWAY') } {
        Exec $Py @('scripts\break_scenarios.py', 'run', 'B')
    }
}

function T-break-C {
    Need-Venv
    # JSON_HEARTBEAT_S stays set for the alb line too: alb depends on gateway, and
    # `compose up alb` could otherwise recreate the gateway with the default 5 s heartbeat.
    With-Env @{ JSON_HEARTBEAT_S = '2' } {
        Compose @('up', '-d', 'gateway'); Wait-Ready
        Compose @('--profile', 'alb', 'up', '-d', 'alb')
    }
    try {
        With-Env @{ LLM_API_KEY = (Get-Key); BASE_URL = 'http://localhost:8015' } {
            Exec $Py @('scripts\break_scenarios.py', 'run', 'C')
        }
    } finally {
        Compose @('up', '-d', 'gateway')
    }
}

function T-break-D {
    Need-Venv
    With-Env @{ DEMO_SECRET_IN_PROMPT = 'true'; SAFETY_MODE = (Get-Var 'MODE' 'input_output') } {
        Compose @('up', '-d', 'gateway'); Wait-Ready
    }
    try {
        With-Env @{ LLM_API_KEY = (Get-Key); BASE_URL = (Get-Var 'GATEWAY') } {
            Exec $Py @('scripts\break_scenarios.py', 'run', 'D')
        }
    } finally {
        Compose @('up', '-d', 'gateway')
    }
}

function T-break-H { Need-Venv; Exec $Py @('scripts\break_local.py', 'context') }
function T-break-I { Need-Venv; Exec $Py @('scripts\break_local.py', 'crash') }
function T-break-J { Need-Venv; Exec $Py @('scripts\break_local.py', 'oom') }
function T-break-K { Need-Venv; Exec $Py @('scripts\break_local.py', 'stampede') }

# ------------------------------------------------------------------ main
$envSnapshot = @{}
Get-ChildItem env: | ForEach-Object { $envSnapshot[$_.Name] = $_.Value }
$oldConsoleEncoding = [Console]::OutputEncoding
$exitCode = 0
Push-Location $Root
try {
    [Console]::OutputEncoding = $Utf8   # read Python's UTF-8 output correctly

    Import-DotEnv
    foreach ($o in @($Overrides | Where-Object { $_ })) {   # NAME=value, like make overrides
        $i = $o.IndexOf('=')
        if ($i -lt 1) { throw "Unexpected argument '$o' (expected NAME=value)" }
        Set-Var $o.Substring(0, $i) $o.Substring($i + 1)
    }

    # Which Python environment: VENV=<folder> > the activated one > .venv in the project
    $v = Get-Var 'VENV'
    if (-not $v) { $v = Get-Var 'VIRTUAL_ENV' }
    if ($v) {
        if (-not [IO.Path]::IsPathRooted($v)) { $v = Join-Path $Root $v }
        $VenvDir = [IO.Path]::GetFullPath($v)
    }
    $Py = Join-Path $VenvDir 'Scripts\python.exe'
    if ($Target -ne 'help') { Write-Host "python: $Py" -ForegroundColor DarkGray }

    # Makefile defaults
    if (-not (Get-Var 'MODEL_DIR'))  { Set-Var 'MODEL_DIR'  './models' }
    if (-not (Get-Var 'MODEL_FILE')) { Set-Var 'MODEL_FILE' 'Qwen3.5-2B-Q4_K_M.gguf' }
    if (-not (Get-Var 'MODEL_REPO')) { Set-Var 'MODEL_REPO' 'unsloth/Qwen3.5-2B-GGUF' }
    if (-not (Get-Var 'GATEWAY'))    { Set-Var 'GATEWAY'    'http://localhost:8000' }
    # Windows x86-64 needs amd64 images; compose defaults to arm64 (Apple Silicon)
    if ((Get-HostArch) -ne 'ARM64') {
        if (-not (Get-Var 'LLAMA_PLATFORM')) { Set-Var 'LLAMA_PLATFORM' 'linux/amd64' }
        if (-not (Get-Var 'PY_PLATFORM'))    { Set-Var 'PY_PLATFORM'    'linux/amd64' }
    }
    # Python on Windows: UTF-8 for files and pipes (avoids UnicodeEncodeError on symbols)
    Set-Var 'PYTHONUTF8' '1'
    Set-Var 'PYTHONIOENCODING' 'utf-8'

    $fn = "T-$Target"
    if (-not (Get-Command $fn -CommandType Function -ErrorAction SilentlyContinue)) {
        Write-Host "Unknown target '$Target'. Targets:" -ForegroundColor Yellow
        T-help
        $exitCode = 2
    } else {
        & $fn
    }
} catch {
    Write-Host ("make.ps1 {0}: {1}" -f $Target, $_.Exception.Message) -ForegroundColor Red
    $exitCode = 1
} finally {
    Pop-Location
    [Console]::OutputEncoding = $oldConsoleEncoding
    # put the environment back exactly as it was
    @(Get-ChildItem env:) | Where-Object { -not $envSnapshot.ContainsKey($_.Name) } | ForEach-Object { Set-Var $_.Name $null }
    foreach ($k in $envSnapshot.Keys) {
        if ([Environment]::GetEnvironmentVariable($k, 'Process') -ne $envSnapshot[$k]) { Set-Var $k $envSnapshot[$k] }
    }
}
exit $exitCode
