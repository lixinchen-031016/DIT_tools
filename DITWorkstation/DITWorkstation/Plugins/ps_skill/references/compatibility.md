# 版本与双应用兼容性

## 运行环境要求

| 组件 | 要求 | 说明 |
| --- | --- | --- |
| Python | 3.10 或更高 | 核心 `psraw.py` 命令所需 |
| macOS 核心功能 | 能运行 Python 3.10 的 macOS | 写入和检查 sidecar 不要求安装 Adobe 软件 |
| Windows 核心功能 | 建议 Windows 10 或更高 | 写入和检查 sidecar 不要求安装 Adobe 软件 |
| Linux 核心功能 | Python 3.10+ | 支持 `plan`、`apply`、`inspect`、`parameters`、`adjust`、`targets`，不支持原生 Camera Raw / Lightroom |
| Photoshop / Camera Raw | 推荐 Camera Raw 13.0 / Photoshop 2021 或更高 | `Adobe Standard`、`PerspectiveUpright="0"`、`ProcessVersion=11.0` 全版本可用 |
| Lightroom Classic | 推荐 Lightroom Classic 10.0（2020）或更高；共享 XMP 预设目录需 7.3+ | 与 Camera Raw 共用 ACR 引擎；默认 `Adobe Standard` 可原样回写；不持久化 `AutoTone`；DNG 不读 sidecar |
| 当前验证环境 | Photoshop 2027（28.0.1）/ Camera Raw 19.0.1；Lightroom Classic 16.0.1 | 已验证 `--target auto` sidecar 读取、实际渲染与回写；Lightroom 实测请求 `Adobe Color` 时回退为 `Adobe Standard` 并写入 `crs:MissingCameraProfile="Adobe Color"`，故技能基线统一 `Adobe Standard` |

核心 XMP 写入器不依赖任何 Adobe 应用。系统版本和 Adobe 版本只在打开、读取、渲染或导出 sidecar 时产生影响。

## 共用与差异总览

Camera Raw 与 Lightroom Classic 使用同一套 Camera Raw 渲染引擎与 `crs:` XMP 命名空间。**全局标量参数完全共用**：基本、曲线、细节、混色器、颜色分级、效果、光学、几何、校准、裁剪的字段名、类型、范围和 key 无需按目标改写。适配只在这些边界发生：

| 维度 | Camera Raw（Photoshop 内置） | Lightroom Classic | 技能处理 |
| --- | --- | --- | --- |
| 专有 RAW 传输 | 同目录 `<文件名>.xmp` | 同目录 `<文件名>.xmp` | 共用同一 sidecar，`--target auto` 默认双端可读 |
| DNG / TIFF / JPEG / PSD | 设置嵌入文件本身；DNG 仅在首选项改为 sidecar 存储时可读 `.xmp` | 设置嵌入文件本身，不读 `.xmp` sidecar | 默认跳过 DNG 并在报告提示；仅 `--include-dng` 强制生成，且不改写 DNG |
| 回读触发 | 每次打开 RAW 自动读取同目录 sidecar | 导入时自动读取；已导入照片须“元数据 > 从文件读取元数据” | `apply`/`adjust` 写入前关闭 Lightroom 或确认其未开启自动写 XMP，避免目录回写覆盖 |
| 权威来源 | sidecar 本身 | 目录数据库 `.lrcat` | Lightroom 端冲突由用户在“从文件读取 / 覆盖设置 / 什么都不做”中选择；技能不操作目录 |
| 回写 | Camera Raw 点“完成/存储”回写 sidecar | 默认只写目录；需“自动将更改写入 XMP”或手动“将元数据保存到文件” | 核心只需生成 sidecar；回写由应用完成 |
| 预设目录 | 共享 CameraRaw/Settings | 共享 CameraRaw/Settings（7.3+）+ 旧 Develop Presets / Settings | `--target lightroom-classic` 额外搜索 Lightroom 目录；`camera-raw` 只搜共享目录 |
| 自动调整开关 | `crs:AutoTone` 为持久开关 | 无等价持久字段；“自动”是一次性计算并写入滑块的动作 | 基线仍写 `AutoTone=True` 保留 ACR 原效果；报告给出 Lightroom 告警，确定性需求用显式滑块或 `--no-auto` |
| 局部蒙版 / AI 蒙版 / 修复 | 结构化节点存于 XMP（如 `MaskGroupBasedCorrections`） | 15.0+ 对重型蒙版/AI 另生成同名 `.acr` sidecar | 标量参数不支持；技能不创建、不修改、不删除 `.acr`；此类内容用各自版本原生预设 |
| 界面路径 | Camera Raw 对话框；独立“Camera Raw 滤镜”不读 RAW sidecar | “修改照片”模块；批量经目录/同步 | 文档给出两端路径，`open` 仅用于 Photoshop |
| 导出 | Camera Raw 图形界面存储（可选扩展） | 自身“文件 > 导出” | 导出扩展只管 Camera Raw，不承诺 Lightroom |
| Lightroom 云端版 | — | — | **不支持 sidecar 写入**；仅桌面版“本地 / Local”标签页读写 sidecar 且能力有限；应改用 Lightroom Classic 或导入 XMP 预设 |

机器可读差异矩阵在 `references/parameter-catalog.json` 的 `shared_engine` / `targets` / `compat_overrides` / `target_differences`，可运行 `python3 scripts/psraw.py targets --json`。

## 术语差异（同一字段，不同 UI 名称）

| 参数 key / XMP | Camera Raw 中文 | Lightroom Classic 中文 | 备注 |
| --- | --- | --- | --- |
| `dehaze` / `crs:Dehaze` | 去除薄雾 / 去薄雾 | 去朦胧 | 译名随版本略有差异；LrC 7.3+ 在基本面板，旧版在效果面板 |
| `whites` / `blacks` | 白色 / 黑色 | 白色色阶 / 黑色色阶 | 均为 `crs:Whites2012` / `crs:Blacks2012` |
| `exposure` / `crs:Exposure2012` | 曝光 | 曝光度 | 数值与范围一致（-5 至 +5 EV） |
| `post_crop_vignette_*` | 裁剪后晕影 | 效果 > 裁剪后暗角 | 字段 `crs:PostCropVignette*` 一致 |
| `grain_frequency` | 颗粒频率（新版帮助亦称粗糙度） | 粗糙度（Roughness） | `crs:GrainFrequency` |
| `sharpness` | 锐化（数量） | 锐化量 | `crs:Sharpness` |
| `perspective_upright` | 几何面板 Upright | 变换面板 Upright | 取值 0-5 一致 |
| `lens_profile_*` / `auto_lateral_ca` / `defringe_*` | 光学面板 | 镜头校正面板 | 字段一致 |
| `auto_tone` | 自动调整（持久开关） | 基本面板“自动”按钮（一次性动作） | `crs:AutoTone` 见上表 |

以上 Lightroom 中文名已作为别名写入 `parameter-catalog.json`，`--instruction` 与 `--set` 都可直接使用。

## 版本控制字段

关键 XMP 元数据：

- `crs:Version`：写入设置所使用的 Camera Raw 版本。
- `crs:CompatibleVersion`：Camera Raw 兼容性元数据。
- `crs:ProcessVersion`：RAW 处理管线版本。
- `crs:CameraProfile`：配置文件名称，双端统一默认 `Adobe Standard`（所有版本可用）。`Adobe Color` 需要 Camera Raw 11+ / Lightroom Classic 7.3+，且实测 Lightroom Classic 16.0.1 会把 sidecar 中的 `Adobe Color` 归一为 `Adobe Standard` 回写，因此仅在确认两端都原样支持时才手动 `--profile "Adobe Color"`。

使用 `--preset auto` 找到预设时，会保留预设自身的版本元数据。无外部依赖的内置基础 XMP 使用 `crs:Version="16.0"` 和 `crs:ProcessVersion="11.0"`。新版 Camera Raw / Lightroom Classic 通常会把旧设置迁移到当前处理版本；旧版可能忽略未知字段，或提示升级处理版本。ColorGrade* 颜色分级字段需要 Lightroom Classic 7.3+ / Camera Raw 11+；更旧版本使用 SplitToning*（版本差异，两端一致）。

## 推荐版本策略

### Camera Raw 13.0 / Photoshop 2021 或 Lightroom Classic 10 或更高

使用默认流程与 `--target auto`：

```bash
python3 scripts/psraw.py apply --folder "<RAW目录>"
python3 scripts/psraw.py apply --folder "<RAW目录>" --target lightroom-classic
```

这是 `Adobe Standard`、`PerspectiveUpright="0"`、Auto、降噪和光学参数的推荐基线，同一份 sidecar 两端均可读并原样保留配置文件。

### Camera Raw 12.x / Lightroom Classic 9 或更旧版本

不要猜测版本号，也不要直接复制新版本 XMP。应先使用目标应用版本导出一个空白/Zeroed XMP 或简单预设，再作为模板使用：

```bash
python3 scripts/psraw.py apply \
  --folder "<RAW目录>" \
  --preset none \
  --template "/path/to/zeroed-from-target-version.xmp" \
  --profile "Adobe Standard"
```

`Adobe Standard` 为统一默认，通常无需显式传 `--profile`。如果个别旧版本或相机文件没有 `Adobe Standard`，改用该版本实际存在的配置文件：

```bash
--profile "Camera Standard"
```

`--profile "Adobe Color"` 只在确认 Camera Raw 与 Lightroom Classic 两端版本都支持且需要该配置文件时手动使用。

脚本会保留模板中的 `crs:Version`、`CompatibleVersion` 和 `ProcessVersion`，只替换请求指定的调整字段。批量处理前应先测试一到两张。

### Lightroom Classic 额外注意

- 模板/预设应尽量从目标 Lightroom Classic 版本对应的 Camera Raw 版本导出；共享 CameraRaw/Settings 目录下两端预设通用。
- 已导入目录的照片在运行外部 `apply` / `adjust` 前，建议先关闭 Lightroom Classic（或至少确认未对同批照片开启“自动将更改写入 XMP”并正在编辑），否则其回写可能覆盖刚写入的 sidecar。
- 再次打开 Lightroom Classic 后，在“图库”模块选中照片执行“元数据 > 从文件读取元数据”；若提示目录与文件元数据冲突，按“从磁盘读入设置”才会采用外部 sidecar（此操作会覆盖目录内的同名设置，不可逆）。
- Lightroom Classic 15.0+ 若对照片做过蒙版/AI 重编辑，会在同目录生成额外 `.acr` sidecar；不要删除 `.acr`，技能不读取也不修改它。
- 配置文件统一使用 `Adobe Standard`。Lightroom Classic 16.0.1 实测读取 `crs:CameraProfile="Adobe Color"` 后回退为 `Adobe Standard` 回写，并留下 `crs:MissingCameraProfile="Adobe Color"` 与 `crd:CameraProfile`（该环境未命中 `Adobe Color` profile）；统一 `Adobe Standard` 可避免回退与缺失告警。如需其他配置文件，先在目标两端小批量核对回写结果。

### 使用目标版本原生预设

如果需要保留 `Polished Portrait` 或其他预设，应从同一应用版本导出该预设，再明确传入：

```bash
python3 scripts/psraw.py apply \
  --folder "<RAW目录>" \
  --preset "/path/to/version-native-preset.xmp"
```

同时传入预设和 `--template` 时，预设优先。如果目标是最大兼容性而不是固定预设，应使用 `--preset none --template ...`。

### 新版 Camera Raw / Lightroom Classic

通常不需要特殊适配。新版可以读取旧 XMP，并在需要时迁移。为获得最干净的结果：

1. 从新版本导出空白/Zeroed XMP。
2. 使用 `--preset none --template ...` 传入。
3. 或使用同版本预设：`--preset ...`。
4. 大批量处理前运行 `scripts/psraw.py inspect` 检查 sidecar。

这样可以避免只由新版消费的 sidecar 继续保留较旧的 `crs:Version`。

## 动态调整

`parameters` 会列出支持的标量字段、有效范围和 `compat_overrides`。`adjust` 只写入指定字段，因此同样适用于旧版和新版，也同时适用于 Camera Raw 与 Lightroom Classic。目标应用不认识的字段可能被忽略或迁移；批量处理前应通过 `parameters --json` 确认 XMP 名称，并先测试一张照片。

## 限制

- RAW 格式支持与 XMP 兼容性是两个独立问题。新相机仍可能需要更新 Camera Raw / Lightroom Classic；无法更新时，可用兼容的 Adobe 工具转换为 DNG（但本技能的 sidecar 流程默认不处理 DNG）。
- DNG 不参与默认 sidecar 流程：Lightroom Classic 不读 DNG 的 `.xmp`；为不改写原始文件，技能不嵌入 DNG。需要处理 DNG 请在目标应用中直接调整或导出嵌入 XMP 的副本。
- 局部蒙版、AI 蒙版、修复画笔、点曲线等结构化内容无法用标量字段表达；Lightroom Classic 15.0+ 的 `.acr` sidecar 不由本技能生成或修改。
- Lightroom 云端版（desktop 云目录 / mobile / web）不支持作为 sidecar 目标；仅桌面版 Local 标签页可读写 sidecar 且能力有限。
- `crs:AutoTone` 在 Lightroom Classic 端语义不保证与 Camera Raw 相同；需要确定性跨端结果时使用显式滑块值。
- 技能不会自行发明未来 Camera Raw / Lightroom 新增字段。需要新字段时，应使用对应版本的原生模板或预设。
- sidecar 校验通过只说明 XMP 结构符合约定，不代表所有 Camera Raw / Lightroom Classic 版本对该设置的渲染结果完全一致；本技能已在本机 Photoshop 2027 / Camera Raw 19.0.1 与 Lightroom Classic 16.0.1 上验证 sidecar 读取、渲染与回写，但其他版本/机型的渲染结果仍需在目标机确认。
- Lightroom Classic 对 SDK 的 `applyDevelopSettings` 改动在当前测试中未立即触发 sidecar 自动落盘，显式 `photo:saveMetadata()` 才完成回写；真实界面滑动调整后的自动写 XMP 行为请在目标版本确认。
