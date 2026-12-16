<#
.SYNOPSIS
  Windows PowerShell 5.1 port of scripts/run_evidence.sh.

.DESCRIPTION
  Every measurement for the README, before (the W12 base gateway) and after (this repo).
  Output: results\windows\*.txt and *.json (RESULTS_DIR=... to change). All steps take
  ~50 minutes. Needs `.\make.ps1 up` first.

    .\scripts\run_evidence.ps1                 # all steps
    .\scripts\run_evidence.ps1 C I K           # selected steps

  Steps: capacity load ramp A B Bub C D H I J K summary

  BASELINE_GATEWAY_DIR = the "before" gateway. Default: ..\W12\capstone-llm-serving\services\gateway
  as in the bash script, else ..\..\capstone-llm-serving\services\gateway if that exists.
  Only steps A B C D need it.

  Python: VENV=<folder> > the activated venv > .venv, like make.ps1.
  .env is loaded for the run; your PowerShell window's environment is put back afterwards.
  As in the bash script, a failing step is logged and the next step still runs.

  If scripts are blocked:
    powershell -ExecutionPolicy Bypass -File .\scripts\run_evidence.ps1 [steps]
#>
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Steps)

Set-StrictMode -Version 2
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is very slow in 5.1 with the progress bar on

$Root = Split-Path $PSScriptRoot -Parent
$Utf8 = New-Object System.Text.UTF8Encoding $false
$AllSteps = @('capacity', 'load', 'ramp', 'A', 'B', 'Bub', 'C', 'D', 'H', 'I', 'J', 'K', 'summary')

# ------------------------------------------------------------------ environment
function Get-Var([string]$Name, [string]$Default = '') {
    $v = [Environment]::GetEnvironmentVariable($Name, 'Process')
    if ([string]::IsNullOrEmpty($v)) { return $Default } else { return $v }
}
function Set-Var([string]$Name, [string]$Value) { [Environment]::SetEnvironmentVariable($Name, $Value, 'Process') }

function Import-DotEnv {   # same rules as make.ps1
    $f = Join-Path $Root '.env'
    if (-not (Test-Path $f)) { throw ".env not found. Run '.\make.ps1 env' first." }
    foreach ($line in [IO.File]::ReadAllLines($f)) {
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

# Set environment variables for one block, then put the old values back.
function With-Env([hashtable]$Vars, [scriptblock]$Body) {
    $old = @{}
    foreach ($k in $Vars.Keys) { $old[$k] = [Environment]::GetEnvironmentVariable($k, 'Process'); Set-Var $k ([string]$Vars[$k]) }
    try { & $Body }
    finally { foreach ($k in $old.Keys) { Set-Var $k $old[$k] } }
}

# ------------------------------------------------------------------ running programs
function Quote-Arg([string]$a) { if ($a -match '[\s"]') { return '"' + $a.Replace('"', '\"') + '"' } else { return $a } }

# Start a program with stdout+stderr going to $OutFile. Start-Process, because PowerShell 5.1 turns
# redirected stderr into errors. stderr is appended after stdout when the program ends.
function Start-ToFile([string]$File, [string[]]$ArgList, [string]$OutFile, [string]$WorkDir = $Root) {
    $out = [IO.Path]::GetFullPath((Join-Path $Root $OutFile))
    $p = Start-Process -FilePath $File -ArgumentList (($ArgList | ForEach-Object { Quote-Arg $_ }) -join ' ') `
        -WorkingDirectory $WorkDir -NoNewWindow -PassThru -RedirectStandardOutput $out -RedirectStandardError "$out.err"
    return @{ Proc = $p; Out = $out }
}
function Complete-ToFile($h) {
    $h.Proc.WaitForExit()
    $err = "$($h.Out).err"
    if (Test-Path $err) {
        $e = [IO.File]::ReadAllText($err)
        if ($e.Length -gt 0) { [IO.File]::AppendAllText($h.Out, $e, $Utf8) }
        Remove-Item -Force $err
    }
}
function Run-ToFile([string]$File, [string[]]$ArgList, [string]$OutFile, [string]$WorkDir = $Root) {
    Complete-ToFile (Start-ToFile $File $ArgList $OutFile $WorkDir)
}
# Run and append to $OutFile (the D steps run three times into one file).
function Run-AppendFile([string]$File, [string[]]$ArgList, [string]$OutFile) {
    $tmp = "$OutFile.part"
    Run-ToFile $File $ArgList $tmp
    $t = [IO.Path]::GetFullPath((Join-Path $Root $tmp))
    [IO.File]::AppendAllText([IO.Path]::GetFullPath((Join-Path $Root $OutFile)), [IO.File]::ReadAllText($t), $Utf8)
    Remove-Item -Force $t
}
# A command whose output is thrown away (bash: >/dev/null 2>&1). Never throws.
function Quiet([string]$File, [string[]]$ArgList) {
    $p = Start-Process -FilePath $File -ArgumentList (($ArgList | ForEach-Object { Quote-Arg $_ }) -join ' ') `
        -WorkingDirectory $Root -NoNewWindow -Wait -PassThru `
        -RedirectStandardOutput (Join-Path $env:TEMP 'run_evidence.out') -RedirectStandardError (Join-Path $env:TEMP 'run_evidence.err')
    return $p.ExitCode
}
function New-Empty([string]$OutFile) { [IO.File]::WriteAllText([IO.Path]::GetFullPath((Join-Path $Root $OutFile)), '', $Utf8) }

# ------------------------------------------------------------------ helpers (same names as the bash script)
function Log([string]$Msg) {
    $line = '[{0}] {1}' -f (Get-Date -Format HH:mm:ss), $Msg
    Write-Host $line
    [IO.File]::AppendAllText((Join-Path $Root "$R\evidence.log"), $line + "`r`n", $Utf8)
}

function Test-Url([string]$Url) {
    try { return ((Invoke-WebRequest $Url -UseBasicParsing -TimeoutSec 5).StatusCode -eq 200) } catch { return $false }
}
function Wait-ReadyUrl([string]$Url) {
    for ($i = 0; $i -lt 120; $i++) { if (Test-Url $Url) { return $true }; Start-Sleep -Seconds 2 }
    Write-Host "  not ready: $Url" -ForegroundColor Yellow
    return $false
}

function Get-LlamaMetric {
    try { return (Invoke-WebRequest 'http://localhost:8090/metrics' -UseBasicParsing -TimeoutSec 5).Content } catch { return '' }
}
# Wait until llama-server has no request in progress.
function Drain {
    for ($i = 0; $i -lt 150; $i++) {
        $m = [regex]::Match((Get-LlamaMetric), '(?m)^llamacpp:requests_processing\s+(\S+)')
        if ($m.Success -and [int][double]$m.Groups[1].Value -eq 0) { return }
        Start-Sleep -Seconds 2
    }
}

function Artillery-Run([string]$Target, [string]$Name, [string]$Config) {
    Run-ToFile $Art @('run', '--target', $Target, '--output', "..\$R\$Name.json", $Config) "$R\$Name.txt" (Join-Path $Root 'load-test')
}
function Start-Artillery([string]$Target, [string]$Name, [string]$Config) {   # bash: artillery_run ... &
    return (Start-ToFile $Art @('run', '--target', $Target, '--output', "..\$R\$Name.json", $Config) "$R\$Name.txt" (Join-Path $Root 'load-test'))
}

# (Re)create llama + gateway with overrides, wait for the model.
function Set-Stack([hashtable]$Overrides = @{}) {
    With-Env $Overrides { $null = Quiet 'docker' @('compose', 'up', '-d', 'llama', 'gateway') }
    Start-Sleep -Seconds 3
    $null = Wait-ReadyUrl "$GW/ready"
}

function Get-BaseDir {
    $d = Get-Var 'BASELINE_GATEWAY_DIR'
    if (-not $d) {
        $d = Join-Path $Root '..\W12\capstone-llm-serving\services\gateway'
        $alt = Join-Path $Root '..\..\capstone-llm-serving\services\gateway'
        if (-not (Test-Path $d) -and (Test-Path $alt)) { $d = $alt }
    } elseif (-not [IO.Path]::IsPathRooted($d)) { $d = Join-Path $Root $d }
    if (-not (Test-Path (Join-Path $d 'Dockerfile'))) { throw "baseline gateway not found at $d (set BASELINE_GATEWAY_DIR)" }
    return [IO.Path]::GetFullPath($d)
}

# The unmodified W12 gateway, in front of the same llama-server.
function Start-Baseline([string]$Mode = 'off') {
    $dir = Get-BaseDir
    $null = Quiet 'docker' @('rm', '-f', 'mcc-baseline', 'mcc-baseline-alb')
    if ((Quiet 'docker' @('build', '-q', '-t', 'mcc-baseline', $dir)) -ne 0) { throw "docker build failed for $dir" }
    $null = Quiet 'docker' @('run', '-d', '--name', 'mcc-baseline', '-p', '127.0.0.1:8100:8000', '--network', 'mini-claude_default',
        '-e', 'INFERENCE_URL=http://llama:8080', '-e', 'EMIT_METRICS=false', '-e', "SAFETY_MODE=$Mode", 'mcc-baseline')
    $null = Wait-ReadyUrl "$BASE/health"
}
function Stop-Baseline { $null = Quiet 'docker' @('rm', '-f', 'mcc-baseline', 'mcc-baseline-alb') }

# The same idle-timeout proxy, in front of the baseline.
function Start-BaselineAlb {
    $null = Quiet 'docker' @('run', '-d', '--name', 'mcc-baseline-alb', '-p', '127.0.0.1:8016:80', '--network', 'mini-claude_default',
        '-e', "ALB_IDLE_TIMEOUT=$IDLE", '-e', 'ALB_UPSTREAM=http://mcc-baseline:8000', '-e', 'NGINX_ENVSUBST_FILTER=^ALB_',
        '-v', ((Join-Path $Root 'infra\local\alb') + ':/etc/nginx/templates:ro'), 'nginx:1.27-alpine')
    Start-Sleep -Seconds 2
}

function Break-Scenario([string]$Url, [string]$Scenario, [string]$OutFile, [switch]$Append) {
    With-Env @{ BASE_URL = $Url } {
        if ($Append) { Run-AppendFile $Py @('scripts\break_scenarios.py', 'run', $Scenario) $OutFile }
        else         { Run-ToFile     $Py @('scripts\break_scenarios.py', 'run', $Scenario) $OutFile }
    }
}

# ------------------------------------------------------------------ steps
function Step-capacity {
    Log 'capacity (4 slots)'; Set-Stack
    Run-ToFile $Py @('scripts\measure_throughput.py', '--url', $GW, '--slots', '4', '--recommend', '--json', "$R\capacity.json") "$R\capacity.txt"
}
function Step-load {
    Log 'containment (4 slots)'; Artillery-Run $GW 'containment' 'load-test-containment.yml'; Drain
    Log 'collapse (4 slots)';    Artillery-Run $GW 'collapse' 'load-test.yml'; Drain
}
function Step-ramp {   # make.ps1's port of scripts/ttft_ramp.sh (writes results\windows\ttft-*)
    Log 'streaming TTFT ramp 1-16 users'
    With-Env @{ VENV = $VenvDir; GATEWAY = $GW } {
        Run-ToFile 'powershell.exe' @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $Root 'make.ps1'), 'ttft-ramp') "$R\ttft-ramp.log"
    }
    Drain
}
function Step-A {
    Log 'A baseline: 1 slot, collapse'; Set-Stack @{ LLAMA_PARALLEL = '1'; LLAMA_CTX = '4096'; CTX_PER_SLOT = '4096' }; Start-Baseline
    Artillery-Run $BASE 'A-baseline' 'load-test.yml'; Drain
    Log 'A clone: 1 slot, collapse'; Artillery-Run $GW 'A-clone' 'load-test.yml'; Drain; Stop-Baseline; Set-Stack
}
function Step-B {
    Log 'B baseline: long prompts + containment'; Set-Stack; Start-Baseline
    $bg = Start-Artillery $BASE 'B-baseline-containment' 'load-test-containment.yml'; Start-Sleep -Seconds 30
    Break-Scenario $BASE 'B' "$R\B-baseline-long.txt"; Complete-ToFile $bg; Drain; Stop-Baseline
    Log 'B clone (lane only, llama -b 2048 -ub 512): long prompts + containment'; Set-Stack @{ LLAMA_BATCH = '2048'; LLAMA_UBATCH = '512' }
    $bg = Start-Artillery $GW 'B-clone-containment' 'load-test-containment.yml'; Start-Sleep -Seconds 30
    Break-Scenario $GW 'B' "$R\B-clone-long.txt"; Complete-ToFile $bg; Drain; Set-Stack
}
function Step-Bub {   # Defend evidence: a smaller llama batch bounds how long one prefill step stalls decoding
    Log 'B clone + llama -b 256 -ub 256 (the default)'; Set-Stack @{ LLAMA_BATCH = '256'; LLAMA_UBATCH = '256' }
    $bg = Start-Artillery $GW 'B-clone-ub256-containment' 'load-test-containment.yml'; Start-Sleep -Seconds 30
    Break-Scenario $GW 'B' "$R\B-clone-ub256-long.txt"; Complete-ToFile $bg; Drain; Set-Stack
}
function Step-C {
    Log "C baseline: $IDLE idle proxy"; Set-Stack; Start-Baseline; Start-BaselineAlb
    Break-Scenario 'http://localhost:8016' 'C' "$R\C-baseline.txt"
    Start-Sleep -Seconds 3
    $slots = ((Get-LlamaMetric) -split "`n" | Where-Object { $_ -match '^llamacpp:requests_processing' }) -join "`n"
    [IO.File]::WriteAllText((Join-Path $Root "$R\C-baseline-slots-after.txt"), $slots + "`n", $Utf8)
    Drain; Stop-Baseline
    Log "C clone: $IDLE idle proxy, JSON heartbeat 2 s"; Set-Stack @{ JSON_HEARTBEAT_S = '2' }
    With-Env @{ ALB_IDLE_TIMEOUT = $IDLE; JSON_HEARTBEAT_S = '2' } {   # 2 s here too: alb's depends_on could recreate the gateway
        $null = Quiet 'docker' @('compose', '--profile', 'alb', 'up', '-d', 'alb')
    }
    Start-Sleep -Seconds 2
    Break-Scenario 'http://localhost:8015' 'C' "$R\C-clone.txt"; Drain
    $null = Quiet 'docker' @('compose', '--profile', 'alb', 'stop', 'alb'); Set-Stack
}
function Step-D {
    Log 'D baseline: secret in prompt, naive filter x3'; Start-Baseline 'input_output'
    New-Empty "$R\D-baseline.txt"; 1..3 | ForEach-Object { Break-Scenario $BASE 'D' "$R\D-baseline.txt" -Append }; Stop-Baseline
    Log 'D clone: same demo setup + normalized filter x3'; Set-Stack @{ DEMO_SECRET_IN_PROMPT = 'true'; SAFETY_MODE = 'normalized' }
    New-Empty "$R\D-clone-normalized.txt"; 1..3 | ForEach-Object { Break-Scenario $GW 'D' "$R\D-clone-normalized.txt" -Append }
    Log 'D clone: default (no secret in prompt) x3'; Set-Stack
    New-Empty "$R\D-clone-default.txt"; 1..3 | ForEach-Object { Break-Scenario $GW 'D' "$R\D-clone-default.txt" -Append }
}
function Step-H { Log 'H context';  Run-ToFile $Py @('-u', 'scripts\break_local.py', 'context') "$R\H-context.txt" }
function Step-I { Log 'I crash';    Run-ToFile $Py @('-u', 'scripts\break_local.py', 'crash') "$R\I-crash.txt"; $null = Wait-ReadyUrl "$GW/ready" }
function Step-J { Log 'J oom';      Run-ToFile $Py @('-u', 'scripts\break_local.py', 'oom') "$R\J-oom.txt" }
function Step-K { Log 'K stampede'; $null = Wait-ReadyUrl "$GW/ready"; Run-ToFile $Py @('-u', 'scripts\break_local.py', 'stampede') "$R\K-stampede.txt" }
function Step-summary {
    Log 'summary'
    $files = @('containment', 'collapse', 'A-baseline', 'A-clone', 'B-baseline-containment', 'B-clone-containment', 'B-clone-ub256-containment') |
        ForEach-Object { "$R\$_.json" }
    Run-ToFile $Py (@('scripts\summarize_artillery.py') + $files) "$R\summary.md"
}

# ------------------------------------------------------------------ main
$savedEnv = @{}
Get-ChildItem Env: | ForEach-Object { $savedEnv[$_.Name] = $_.Value }
Push-Location $Root
try {
    Import-DotEnv
    Set-Var 'PYTHONUTF8' '1'; Set-Var 'PYTHONIOENCODING' 'utf-8'
    $KEY = (Get-Var 'API_KEYS').Split(',')[0].Split(':')[0]
    Set-Var 'LLM_API_KEY' $KEY

    $v = Get-Var 'VENV'
    if (-not $v) { $v = Get-Var 'VIRTUAL_ENV' }
    if (-not $v) { $v = '.venv' }
    if (-not [IO.Path]::IsPathRooted($v)) { $v = Join-Path $Root $v }
    $VenvDir = [IO.Path]::GetFullPath($v)
    $Py = Join-Path $VenvDir 'Scripts\python.exe'
    if (-not (Test-Path $Py)) { throw "No Python environment at $VenvDir. Run '.\make.ps1 venv' first." }

    $Art = (Get-Command 'artillery.cmd', 'artillery' -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($Art) { $Art = $Art.Source }

    $R = Get-Var 'RESULTS_DIR' 'results\windows'
    New-Item -ItemType Directory -Force (Join-Path $Root $R) | Out-Null
    $GW = 'http://localhost:8000'
    $BASE = 'http://localhost:8100'
    $IDLE = Get-Var 'ALB_IDLE_TIMEOUT' '4s'   # ~15 s on Fargate: the local model is ~3.5x faster

    if (-not $Steps -or $Steps.Count -eq 0) { $Steps = $AllSteps }
    foreach ($s in $Steps) { if ($AllSteps -notcontains $s) { throw "unknown step '$s'. Steps: $($AllSteps -join ' ')" } }
    if (-not $Art -and ($Steps | Where-Object { @('load', 'ramp', 'A', 'B', 'Bub') -contains $_ })) {
        throw 'Artillery not found. Install Node 18+, then: npm i -g artillery'
    }
    Write-Host "python: $Py   results: $R" -ForegroundColor DarkGray

    foreach ($s in $Steps) {
        try { & "Step-$s" }
        catch { Log "step $s failed: $($_.Exception.Message)" }
    }
    Log "done: $($Steps -join ' ')"
} finally {
    Pop-Location
    # put the environment back exactly as it was
    @(Get-ChildItem Env:) | ForEach-Object { if (-not $savedEnv.ContainsKey($_.Name)) { Remove-Item "Env:$($_.Name)" } }
    foreach ($k in $savedEnv.Keys) { Set-Var $k $savedEnv[$k] }
}
