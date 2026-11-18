[CmdletBinding()]
param(
    [ValidateSet('Offline', 'Docker', 'CancelActive', 'CancelStart', 'CancelVerify')]
    [string]$Phase = 'Offline',
    [string]$Image,
    [string]$EvidenceParent,
    [string]$ProjectParent,
    [string]$Evidence
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$repository = Split-Path -Parent $PSScriptRoot
$driver = Join-Path $PSScriptRoot 'windows_acceptance.py'
$arguments = @(
    'run', '--locked', '--no-sync', '--project', $repository, 'python', '-I', '-X', 'utf8', $driver,
    $Phase, '--powershell', $PSVersionTable.PSVersion.ToString()
)
if ($Image) { $arguments += @('--image', $Image) }
if ($EvidenceParent) { $arguments += @('--evidence-parent', $EvidenceParent) }
if ($ProjectParent) { $arguments += @('--project-parent', $ProjectParent) }
if ($Evidence) { $arguments += @('--evidence', $Evidence) }

& uv @arguments
exit $LASTEXITCODE
