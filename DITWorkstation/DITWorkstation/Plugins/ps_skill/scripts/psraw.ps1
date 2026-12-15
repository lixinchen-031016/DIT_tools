$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Entry = Join-Path $ScriptDir "psraw.py"
$Python = $null
foreach ($candidate in @("py", "python3", "python")) {
    $command = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($command) {
        $Python = $command.Source
        if ($candidate -eq "py") {
            & $Python -3 $Entry @args
        } else {
            & $Python $Entry @args
        }
        exit $LASTEXITCODE
    }
}
throw "未找到 Python 3.10+。请安装 Python，或显式使用 Python 解释器运行 psraw.py。"
