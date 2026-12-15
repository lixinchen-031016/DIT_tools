# 可选 Camera Raw 导出扩展（仅 Photoshop Camera Raw）

本目录不属于 `ps-skill` 的默认调整流程。只有用户明确要求生成 JPEG，或明确要求使用 **Photoshop Camera Raw** 存储流程时，才加载此扩展。

**目标限制**：导出适配器只驱动 Photoshop Camera Raw 的图形界面存储，不适用于 Lightroom Classic，也不支持 Lightroom 云端版。Lightroom Classic 请使用自身的“文件 > 导出”。扩展沿用核心的 DNG 边界：默认只处理专有 RAW，DNG 会被跳过（不生成 `.xmp`、不渲染）。

扩展假定核心流程已经生成包含目标设置的有效 sidecar。它不会改变 Adobe Standard/关闭 Upright 的基线策略，也不处理 Lightroom 的 `.acr` sidecar。

## 命令

macOS/Linux Shell：

```bash
./psraw_export.sh \
  --folder "<RAW目录>" \
  --output "<导出目录>" \
  --batch-size 20 \
  --limit 3
```

Windows PowerShell：

```powershell
.\psraw_export.ps1 `
  -Folder "<RAW目录>" `
  -Output "<导出目录>" `
  -BatchSize 20 `
  -Limit 3
```

支持的平台上也可直接调用 Python：

```bash
python3 psraw_export.py \
  --folder "<RAW目录>" \
  --output "<导出目录>" \
  --batch-size 20 \
  --limit 3
```

应始终先用小批量验证。适配器只有在预期输出全部存在时才会成功，缺失输出会返回非零状态。

## macOS 适配器

- 脚本：`export_camera_raw_macos.py`。
- 使用 AppleScript/System Events 选中已载入的 RAW，调用存储，接受现有存储选项，等待输出完成并关闭 Camera Raw。
- 终端、Codex 或调用程序必须拥有辅助功能和自动化权限。
- 存储对话框通过“新出现的窗口”识别，不依赖简体中文标题 `存储选项`。
- Photoshop 会从 `/Applications` 自动查找，也可通过 `--photoshop-app` 指定。
- 默认文件名是 Camera Raw 的“日期 + 原文件名”，通常为 `YYYYMMDD<RAW文件名>.jpg`。
- 如果预期输出文件已存在，默认终止；只有明确传入 `--overwrite` 才会覆盖。

## Windows 适配器

- 脚本：`export_camera_raw_windows.ps1`。
- 使用 Windows Forms `SendKeys` 和 `WScript.Shell.AppActivate` 操作 Camera Raw 存储流程。
- 由于不同 Photoshop/Camera Raw 版本和 Windows UI 策略可能不同，此适配器属于尽力兼容方案。完整运行前应先验证小批量。
- Photoshop 会从 `Program Files\Adobe` 查找，也可通过 `-Photoshop` 指定。
- 如果预期输出文件已存在，默认终止；只有明确传入 `-Overwrite` 才会覆盖。
- 支持 PowerShell 5.1 或 PowerShell 7。

## Linux

Adobe Photoshop 和 Camera Raw 没有原生 Linux 版本。`psraw_export.py` 在 Linux 上会明确报错。Linux 可用于核心参数准备和检查，导出应在 macOS 或 Windows 上执行。

## 安全规则

- 导出前先运行核心 `apply` 和 `inspect`。
- 正常流程不要使用 `--allow-missing-sidecars`。
- 没有用户明确授权时，不要覆盖已有输出文件。
- 只有适配器成功退出，且所有预期输出都存在时，才能报告导出成功。
- Lightroom Classic 不使用本扩展；DNG 不走本扩展的 sidecar 导出流程。
