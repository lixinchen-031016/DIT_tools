# 跨平台与双应用行为说明

## 核心 XMP 流程

`scripts/psraw.py` 只依赖 Python 标准库，支持 Python 3.10+，可在 macOS、Windows 和 Linux 上运行：

- `plan`：检查 RAW / DNG 数量、解析预设、报告目标画像，并在可用时定位 Photoshop 与 Lightroom Classic。
- `apply`：原子写入无损 XMP sidecar。
- `inspect`：验证配置文件、Upright、降噪、光学和色调曲线。
- `parameters`：列出支持的标量参数、XMP 名称、别名、范围和目标兼容提示。
- `adjust`：根据文本或 JSON，仅修改已有 sidecar 中指定的参数。
- `open`：在 macOS 或 Windows 上可选地打开一批 RAW 到 Photoshop 做视觉检查（Lightroom Classic 不适用，请走导入流程）。
- `targets`：输出 Camera Raw 与 Lightroom Classic 的参数/术语/操作/限制差异矩阵。

核心流程不渲染、不导出图片，只通过 sidecar 配置 Camera Raw / Lightroom Classic。

## 目标应用（`--target`）

| 取值 | 说明 |
| --- | --- |
| `auto`（默认） | 双端兼容：只写两端共享的根级 `crs:` 标量字段，sidecar 同时可被 Camera Raw 与 Lightroom Classic 读取 |
| `camera-raw`（别名 `acr` / `ps`） | 面向 Photoshop 内置 Camera Raw / Bridge；预设只搜索 Camera Raw 共享目录 |
| `lightroom-classic`（别名 `lr` / `lrc` / `lightroom`） | 面向 Lightroom Classic 本地目录；预设额外搜索旧 `Develop Presets` / `Settings` 目录 |
| `lightroom-cloud` | 明确不支持：Lightroom 云端版不把本地 XMP sidecar 作为编辑传输方式，命令会报错说明 |

sidecar 的字段内容在三种受支持目标下完全一致；`--target` 只影响预设搜索目录、DNG 提示、报告中的目标画像与告警。Camera Raw 与 Lightroom Classic 共用渲染引擎和 `crs:` 字段，差异说明集中在 `references/compatibility.md` 与 `python3 scripts/psraw.py targets`。

## DNG 传输边界

- **专有 RAW**（ARW/CR2/CR3/NEF/RAF/ORF/RW2 等）：Lightroom Classic 与 Camera Raw 都使用同目录 `<RAW文件名>.xmp` sidecar。
- **DNG**：Lightroom Classic 把设置嵌入 DNG 文件本身，**不读取**独立 `.xmp` sidecar；Camera Raw 默认也写入 DNG 本身，只有首选项把图像设置存储改为 “Sidecar .XMP Files” 时才读取。
- 为守住“不改原始 RAW”的底线，技能不会改写 DNG 内部 XMP，而是默认跳过 DNG，并在 `plan` / `apply` / `adjust` / `inspect` 报告中返回 `dng_skipped` 与 `dng_note`；仅当用户显式 `--include-dng`（只适用于 Camera Raw sidecar 存储场景）时才为 DNG 生成 sidecar。

## macOS

- 核心 sidecar 写入和检查不依赖 Photoshop / Lightroom。
- `open` 会在 `/Applications` 中自动查找 Photoshop，并支持嵌套的 `.app` 路径。
- `plan` 会尝试定位 `/Applications/Adobe Lightroom Classic/Adobe Lightroom Classic.app` 并在报告中列出。
- 打开 Photoshop 是可选行为，不会渲染已配置的 RAW 文件；Lightroom Classic 的查看路径是导入目录后在“修改照片”模块查看。

## Windows

- 核心 sidecar 写入和检查不依赖 Photoshop / Lightroom。
- `open` 会在 `Program Files\Adobe` 下自动查找 `Photoshop.exe`，也可通过 `--photoshop` 指定路径。
- `plan` 会尝试定位 `Program Files\Adobe\Adobe Lightroom Classic\Lightroom.exe` 并在报告中列出。
- 打开 Photoshop 是可选行为，不会渲染已配置的 RAW 文件。

## Linux

Adobe Photoshop、Camera Raw 与 Lightroom Classic 均没有原生 Linux 版本。核心 `plan`、`apply`、`inspect`、`parameters`、`adjust`、`targets` 仍可使用，生成的 sidecar 可在 macOS 或 Windows 的 Camera Raw 或 Lightroom Classic 中继续使用。

## 预设搜索目录

Camera Raw 与 Lightroom Classic 7.3+ 共享 XMP 预设目录；Lightroom Classic 另有旧版与目录内预设目录。

解析顺序：

1. 环境变量 `CAMERA_RAW_SETTINGS_ROOTS`（Camera Raw 共享 Settings 目录；多个目录用系统路径分隔符）。
2. 仅当 `--target` 为 `auto` 或 `lightroom-classic` 时：环境变量 `LIGHTROOM_PRESET_ROOTS`，以及 Lightroom Classic 历史 / 目录内预设目录：
   - macOS：`~/Library/Application Support/Adobe/Lightroom/Develop Presets`、`~/Library/Application Support/Adobe/Lightroom/Settings`
   - Windows：`%APPDATA%\Adobe\Lightroom\Develop Presets`、`%APPDATA%\Adobe\Lightroom\Settings`
   - Linux：`~/.config/Adobe/Lightroom/Develop Presets`、`~/.config/Adobe/Lightroom/Settings`
3. 标准 Camera Raw Settings 目录（两端共享）：
   - macOS：`/Library/Application Support/Adobe/CameraRaw/Settings` 和 `~/Library/Application Support/Adobe/CameraRaw/Settings`
   - Windows：`%PROGRAMDATA%\Adobe\CameraRaw\Settings` 和 `%APPDATA%\Adobe\CameraRaw\Settings`
   - Linux：`~/.config/Adobe/CameraRaw/Settings` 和 `~/.local/share/Adobe/CameraRaw/Settings`
4. 若 Lightroom Classic 勾选了“将预设与目录保存在同一位置”，预设位于 `<目录>/Lightroom Settings/Settings`，请通过 `LIGHTROOM_PRESET_ROOTS` 追加。

只识别 `.xmp` 预设；Lightroom 旧 `.lrtemplate` 会在 Lightroom Classic 启动时自动转换为 `.xmp` 并写入共享目录，技能不直接解析 `.lrtemplate`。

使用便携版 Adobe 或自定义预设目录时，设置对应的环境变量。

## 版本适配

旧版和新版 Camera Raw / Lightroom Classic 的兼容要求、`--template` 适配方法见 `references/compatibility.md`。

## 导出

导出不属于核心技能，且只驱动 Photoshop Camera Raw 的图形界面存储。独立可选扩展见 `extensions/export/README.md`；Lightroom Classic 请使用自身“文件 > 导出”。
