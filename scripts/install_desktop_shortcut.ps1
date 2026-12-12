param()
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$python = (Resolve-Path -LiteralPath (Join-Path $root '.venv\Scripts\pythonw.exe')).Path
$entry = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'coding_agent_desktop.py')).Path
$icon = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'desktop_web\agent.ico')).Path
$desktop = [Environment]::GetFolderPath('DesktopDirectory')
$destination = Join-Path $desktop 'Coding Agent.lnk'
$previous = Join-Path $desktop 'Coding Agent（DeepSeek）.lnk'
$shell = New-Object -ComObject WScript.Shell
$arguments = '-I -X utf8 "' + $entry + '"'

# Only migrate the legacy shortcut belonging to this checkout.
if (Test-Path -LiteralPath $destination) {
    $current = $shell.CreateShortcut($destination)
    if ($current.TargetPath -ne $python -or $current.Arguments -ne $arguments) {
        throw 'A different Coding Agent shortcut already exists on the desktop.'
    }
} elseif (Test-Path -LiteralPath $previous) {
    $legacy = $shell.CreateShortcut($previous)
    $oldArguments = '-I -X utf8 "' + (Join-Path $PSScriptRoot 'deepseek_desktop.py') + '"'
    if ($legacy.TargetPath -eq $python -and $legacy.Arguments -eq $oldArguments) {
        Rename-Item -LiteralPath $previous -NewName 'Coding Agent.lnk'
    }
}
$shortcut = $shell.CreateShortcut($destination)
$shortcut.TargetPath = $python
$shortcut.Arguments = $arguments
$shortcut.WorkingDirectory = $root
$shortcut.Description = 'Coding Agent · 选择本地项目，使用所选模型处理任务'
$shortcut.IconLocation = "$icon,0"
$shortcut.Save()
Write-Output $destination
