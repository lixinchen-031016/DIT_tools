<#
Windows Camera Raw 图形界面导出适配器，属于尽力兼容方案。

它使用现有的 Camera Raw“存储选项”默认值和 Windows SendKeys。
由于 Camera Raw 界面自动化会受 Photoshop/Camera Raw 版本影响，
应先验证小批量并确认生成文件。适配器只有在所有预期输出都存在时才会报告成功。
#>
param(
    [Parameter(Mandatory = $true)][string]$Folder,
    [Parameter(Mandatory = $true)][string]$Output,
    [int]$BatchSize = 20,
    [int]$Start = 0,
    [int]$Limit = 0,
    [switch]$Recursive,
    [string]$Photoshop = "",
    [string]$CameraRawTitle = "Camera Raw",
    [switch]$Overwrite,
    [switch]$AllowMissingSidecars,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$RawExtensions = @(".3fr",".arw",".cr2",".cr3",".dng",".erf",".fff",".iiq",".kdc",".mef",".mos",".mrw",".nef",".nrw",".orf",".pef",".raf",".raw",".rw2",".rwl",".sr2",".srf",".srw",".x3f")

function Resolve-Photoshop([string]$Explicit) {
    $candidates = @()
    if ($Explicit) { $candidates += $Explicit }
    if ($env:PHOTOSHOP_EXE) { $candidates += $env:PHOTOSHOP_EXE }
    $programFiles = @($env:ProgramFiles, ${env:ProgramFiles(x86)}) | Where-Object { $_ }
    foreach ($root in $programFiles) {
        $candidates += Get-ChildItem -Path (Join-Path $root "Adobe") -Directory -Filter "Adobe Photoshop*" -ErrorAction SilentlyContinue |
            ForEach-Object { Join-Path $_.FullName "Photoshop.exe" }
    }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }
    throw "未找到 Adobe Photoshop。请通过 -Photoshop 指定 Photoshop.exe。"
}

function Expected-Name([System.IO.FileInfo]$RawFile) {
    return "{0}{1}.jpg" -f $RawFile.LastWriteTime.ToString("yyyyMMdd"), $RawFile.BaseName
}

function Wait-CameraRaw($Shell, [string]$Title, [int]$TimeoutSeconds = 180) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if ($Shell.AppActivate($Title)) { return }
        Start-Sleep -Milliseconds 500
    }
    throw "等待 Camera Raw 窗口超时：$Title"
}

function Wait-Outputs([System.IO.FileInfo[]]$Expected, [int]$TimeoutSeconds = 240) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $missing = @($Expected | Where-Object { -not (Test-Path -LiteralPath $_.FullName -PathType Leaf) -or (Get-Item -LiteralPath $_.FullName).Length -le 100000 })
        if ($missing.Count -eq 0) { return @() }
        Start-Sleep -Seconds 1
    }
    return @($Expected | Where-Object { -not (Test-Path -LiteralPath $_.FullName -PathType Leaf) -or (Get-Item -LiteralPath $_.FullName).Length -le 100000 })
}

try {
    Add-Type -AssemblyName System.Windows.Forms
    $folderPath = (Resolve-Path -LiteralPath $Folder).Path
    $outputPath = [System.IO.Path]::GetFullPath($Output)
    $photoshopPath = Resolve-Photoshop $Photoshop

    $files = @(Get-ChildItem -LiteralPath $folderPath -File -Recurse:$Recursive |
        Where-Object { $RawExtensions -contains $_.Extension.ToLowerInvariant() } |
        Sort-Object FullName)
    if ($Start -gt 0) { $files = @($files | Select-Object -Skip $Start) }
    if ($Limit -gt 0) { $files = @($files | Select-Object -First $Limit) }
    if ($files.Count -eq 0) { throw "在 $folderPath 中未找到 RAW 文件" }

    $missingSidecars = @($files | Where-Object { -not (Test-Path -LiteralPath ([System.IO.Path]::ChangeExtension($_.FullName, ".xmp")) -PathType Leaf) })
    if ($missingSidecars.Count -gt 0 -and -not $AllowMissingSidecars) {
        throw "所选 RAW 中有 $($missingSidecars.Count) 个文件缺少 XMP sidecar。请先运行 psraw.py apply，或传入 -AllowMissingSidecars。"
    }

    $expected = @($files | ForEach-Object { Join-Path $outputPath (Expected-Name $_) })
    $conflicts = @($expected | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf })
    if ($conflicts.Count -gt 0 -and -not $Overwrite) {
        throw "已有 $($conflicts.Count) 个输出文件存在。请移动它们，或传入 -Overwrite。"
    }

    if ($BatchSize -lt 1) { $BatchSize = 1 }
    if ($BatchSize -gt 50) { $BatchSize = 50 }

    if ($DryRun) {
        [pscustomobject]@{
            platform = "Windows"
            photoshop = $photoshopPath
            output = $outputPath
            raw_count = $files.Count
            batches = [math]::Ceiling($files.Count / $BatchSize)
            expected_files = $expected
        } | ConvertTo-Json -Depth 4
        exit 0
    }

    [System.IO.Directory]::CreateDirectory($outputPath) | Out-Null
    if ($Overwrite) {
        foreach ($path in $conflicts) { Remove-Item -LiteralPath $path -Force }
    }

    $shell = New-Object -ComObject WScript.Shell
    $started = Get-Date
    $done = 0
    for ($offset = 0; $offset -lt $files.Count; $offset += $BatchSize) {
        $batch = @($files | Select-Object -Skip $offset -First $BatchSize)
        $batchExpected = @($expected | Select-Object -Skip $offset -First $BatchSize)
        if ($Overwrite) {
            foreach ($path in $batchExpected) {
                if (Test-Path -LiteralPath $path -PathType Leaf) { Remove-Item -LiteralPath $path -Force }
            }
        }

        Write-Host ("[{0:D3}-{1:D3}/{2:D3}] 正在打开" -f ($offset + 1), ($offset + $batch.Count), $files.Count)
        $arguments = @($batch | ForEach-Object { '"' + $_.FullName + '"' }) -join " "
        Start-Process -FilePath $photoshopPath -ArgumentList $arguments | Out-Null
        Wait-CameraRaw $shell $CameraRawTitle 180
        Start-Sleep -Seconds ([math]::Max(6, [math]::Min(18, $batch.Count * 0.8)))

        [System.Windows.Forms.SendKeys]::SendWait("^a")
        Start-Sleep -Milliseconds 400
        [System.Windows.Forms.SendKeys]::SendWait("^s")
        Start-Sleep -Seconds 2
        [System.Windows.Forms.SendKeys]::SendWait("{ENTER}")

        $missing = Wait-Outputs $batchExpected 240
        if ($missing.Count -gt 0) {
            throw "存储后未生成以下文件：" + (($missing | ForEach-Object { $_.FullName }) -join ", ")
        }

        Start-Sleep -Seconds 4
        $null = $shell.AppActivate($CameraRawTitle)
        [System.Windows.Forms.SendKeys]::SendWait("{ESC}")
        $done += $batch.Count
        $elapsed = ((Get-Date) - $started).TotalSeconds
        $rate = if ($elapsed -gt 0) { $done / $elapsed } else { 0 }
        Write-Host ("[{0:D3}/{1:D3}] 已导出；{2:N2} 个文件/秒" -f $done, $files.Count, $rate)
    }

    Write-Host ("已完成 {0} 个文件，用时 {1:N1} 秒" -f $done, ((Get-Date) - $started).TotalSeconds)
    exit 0
}
catch {
    Write-Error $_.Exception.Message
    exit 2
}
