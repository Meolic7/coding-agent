[CmdletBinding(DefaultParameterSetName = 'Run')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Login')][switch]$SetKey,
    [Parameter(Mandatory, ParameterSetName = 'Desktop')][switch]$InputJson,
    [Parameter(Mandatory, ParameterSetName = 'Run')][string]$Project,
    [Parameter(Mandatory, ParameterSetName = 'Run')][string]$Task,
    [Parameter(ParameterSetName = 'Run')][switch]$Json,
    [Parameter(ParameterSetName = 'Run')][ValidateSet('deepseek-flash','deepseek-v4-pro')][string]$Model = 'deepseek-flash',
    [Parameter(ParameterSetName = 'Run')][ValidateSet('off','low','high','max')][string]$Effort,
    [Parameter(ParameterSetName = 'Run')][ValidateRange(128, 2000000)][int]$InputLimit,
    [Parameter(ParameterSetName = 'Run')][ValidateRange(1, 384000)][int]$OutputLimit
)

$ErrorActionPreference = 'Stop'
$keyFile = Join-Path $env:LOCALAPPDATA 'coding-harness\coding-harness\deepseek-key.dpapi'
if ($SetKey) {
    Write-Host 'Enter your DeepSeek API key below. Input is hidden.'
    Write-Host 'Windows will encrypt the saved key for your current user account.'
    $secret = Read-Host 'DeepSeek API key' -AsSecureString
    try {
        if ($secret.Length -eq 0) { throw 'Empty API key. No key was saved.' }
        [void][IO.Directory]::CreateDirectory((Split-Path -Parent $keyFile))
        [IO.File]::WriteAllText($keyFile, (ConvertFrom-SecureString $secret))
        Write-Host 'DeepSeek key saved.'
    } finally { $secret.Dispose() }
    return
}

if ($InputJson) {
    $reader = [IO.StreamReader]::new([Console]::OpenStandardInput(), [Text.Encoding]::UTF8)
    try { $request = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
    $Project = $request.project
    $Task = $request.task
    if ($null -ne $request.model) { $Model = $request.model }
    if ($null -ne $request.effort) { $Effort = $request.effort }
    if ($null -ne $request.input_limit) { $InputLimit = $request.input_limit }
    if ($null -ne $request.output_limit) { $OutputLimit = $request.output_limit }
    $Json = $true
}
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$profilePath = Join-Path $PSScriptRoot 'model.deepseek.toml'
$projectPath = (Get-Item -LiteralPath $Project).FullName
$originalPath = $env:PATH
$originalKey = $env:DEEPSEEK_API_KEY
$originalBase = $env:HARNESS_DEEPSEEK_BASE_URL
$originalModel = $env:HARNESS_DEEPSEEK_MODEL
try {
    $env:PATH += ";$env:LOCALAPPDATA\Programs\DockerDesktop\resources\bin;$env:ProgramFiles\Docker\Docker\resources\bin"
    $probe = & $python -I -X utf8 -m coding_harness doctor --require-docker --json
    $code = $LASTEXITCODE
    if ($code -ne 0) { $probe; exit $code }
    $image = ($probe | ConvertFrom-Json).docker.image_id
    if ($image -notmatch '^sha256:[a-f0-9]{64}$') { throw 'Missing local execution image.' }

    if ($InputJson -and $request.desktop_config) { $profilePath = [string]$request.desktop_config }
    $custom = $InputJson -and $request.compatible_config
    if ($custom) {
        $profilePath = [string]$request.compatible_config
    } else {
        $env:HARNESS_DEEPSEEK_BASE_URL = 'https://api.deepseek.com'
        $env:HARNESS_DEEPSEEK_MODEL = $Model
    }
    if (-not $custom -and -not $originalKey) {
        if (-not (Test-Path -LiteralPath $keyFile)) {
            throw 'Run deepseek.ps1 -SetKey first, or set DEEPSEEK_API_KEY for this session.'
        }
        $secret = ConvertTo-SecureString ([IO.File]::ReadAllText($keyFile))
        try {
            $env:DEEPSEEK_API_KEY = [Net.NetworkCredential]::new('', $secret).Password
        } finally { $secret.Dispose() }
    }
    $arguments = @('--config', $profilePath, 'run', '--project', $projectPath, '--task', $Task, '--image', $image)
    if ($InputJson -and $request.state_dir) {
        $arguments = @('--state-dir', [string]$request.state_dir) + $arguments
    }
    if ($InputJson -and $request.continue_from) { $arguments += @('--continue-from', [string]$request.continue_from) }
    if ($InputJson -and $request.context_strategy) { $arguments += @('--context-strategy', [string]$request.context_strategy) }
    if ($Json) { $arguments += '--json' }
    if ($Effort) { $arguments += @('--deepseek-effort', $Effort) }
    if ($InputLimit) { $arguments += @('--model-input-limit', [string]$InputLimit) }
    if ($OutputLimit) { $arguments += @('--model-output-limit', [string]$OutputLimit) }
    if ($InputJson -and $null -ne $request.connect_timeout_seconds) {
        $arguments += @('--connect-timeout-seconds', [string]$request.connect_timeout_seconds)
    }
    if ($InputJson -and $null -ne $request.read_timeout_seconds) {
        $arguments += @('--read-timeout-seconds', [string]$request.read_timeout_seconds)
    }
    if ($InputJson -and $request.announce_run) { $arguments += '--announce-run' }
    if ($InputJson -and $null -ne $request.max_total_tokens) {
        $arguments += @('--max-total-tokens', [string]$request.max_total_tokens)
    }
    if ($InputJson -and $null -ne $request.max_model_turns) {
        $arguments += @('--max-model-turns', [string]$request.max_model_turns)
    }
    if ($InputJson -and $null -ne $request.max_tool_calls) {
        $arguments += @('--max-tool-calls', [string]$request.max_tool_calls)
    }
    # Windows PowerShell 5.1 can strip embedded quotes from native arguments.
    # Pass the argument list as UTF-8 JSON; task text is never parsed as a command.
    $OutputEncoding = [Text.UTF8Encoding]::new($false)
    ConvertTo-Json -InputObject $arguments -Compress | & $python -I -X utf8 -c 'import json,sys; from coding_harness.cli.main import app; app(args=json.load(sys.stdin))'
    $code = $LASTEXITCODE
} finally {
    $env:DEEPSEEK_API_KEY = $originalKey
    $env:HARNESS_DEEPSEEK_BASE_URL = $originalBase
    $env:HARNESS_DEEPSEEK_MODEL = $originalModel
    $env:PATH = $originalPath
}
exit $code
