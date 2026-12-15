$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Entry = Join-Path $ScriptDir "psraw_export.py"
foreach ($candidate in @("py", "python3", "python")) {
    $command = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($command) {
        if ($candidate -eq "py") {
            & $command.Source -3 $Entry @args
        } else {
            & $command.Source $Entry @args
        }
        exit $LASTEXITCODE
    }
}
throw "未找到 Python 3.10+。"
