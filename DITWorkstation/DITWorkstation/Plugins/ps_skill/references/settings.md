# Camera Raw 设置约定（Camera Raw × Lightroom Classic 共用）

生成的 sidecar 会在根级 `rdf:Description` 中写入以下 Camera Raw 参数。如果同名属性已经存在，会覆盖原值，不会重复写入。Camera Raw 与 Lightroom Classic 共用同一套 `crs:` 字段；下表“目标适用”列标出两端行为差异。

| XMP 属性 | 数值 | 含义 | 目标适用 |
| --- | --- | --- | --- |
| `crs:CameraProfile` | `Adobe Standard` | Adobe Standard 原始配置文件 | 两端共用（统一默认；实测 Lightroom Classic 16.0.1 会把 `Adobe Color` 归一为 `Adobe Standard` 回写，故统一用 `Adobe Standard`；`Adobe Color` 仅确认两端版本一致时手动指定） |
| `crs:PerspectiveUpright` | `0` | 关闭 Upright/自动几何校正 | 两端共用（ACR 几何面板 / LrC 变换面板） |
| `crs:PerspectiveVertical` | `0` | 垂直透视归零 | 两端共用 |
| `crs:PerspectiveHorizontal` | `0` | 水平透视归零 | 两端共用 |
| `crs:PerspectiveRotate` | `0.0` | 几何旋转归零 | 两端共用 |
| `crs:PerspectiveScale` | `100` | 不做几何缩放 | 两端共用 |
| `crs:PerspectiveAspect` | `0` | 不调整几何宽高比 | 两端共用 |
| `crs:PerspectiveX` | `0` | X 方向变换归零 | 两端共用 |
| `crs:PerspectiveY` | `0` | Y 方向变换归零 | 两端共用 |
| `crs:AutoTone` | `True` | 开启自动调整 | **Camera Raw 原生持久开关**；Lightroom Classic 无等价持久字段，可能忽略或当作一次性自动步骤；确定性需求用显式滑块或 `--no-auto` |
| `crs:WhiteBalance` | `As Shot` | 使用原照白平衡 | 两端共用 |
| `crs:LuminanceSmoothing` | `50` | 明亮度降噪 50 | 两端共用 |
| `crs:LuminanceNoiseReductionDetail` | `50` | 保留明亮度细节 | 两端共用 |
| `crs:LuminanceNoiseReductionContrast` | `0` | 不增加降噪对比 | 两端共用 |
| `crs:ColorNoiseReduction` | `25` | 颜色降噪 25 | 两端共用 |
| `crs:LensProfileEnable` | `1` | 开启配置文件镜头矫正 | 两端共用（ACR 光学面板 / LrC 镜头校正面板） |
| `crs:LensProfileSetup` | `LensDefaults` | 使用 Adobe 镜头默认值 | 两端共用 |
| `crs:AutoLateralCA` | `1` | 删除色差 | 两端共用 |
| `crs:AlreadyApplied` | `False` | 设置尚未作为成品应用 | 两端共用 |
| `crs:HasSettings` | `True` | 标记 sidecar 已完成配置 | 两端共用 |

启用端点保护时，流程会把 `crs:ToneCurvePV2012` 替换为：

```text
0, 5
32, 30
128, 130
220, 207
245, 227
255, 242
```

Auto 可能重新计算普通全局滑块，但色调曲线不受 Auto 重算影响，因此仍可作为黑白端点保护。该曲线与本地 `ps-photo-mcp` 流程一致。Lightroom Classic 若未按预期处理 `crs:AutoTone`，保护曲线本身仍随 sidecar 生效。

## 传输边界

- 专有 RAW（ARW/CR2/CR3/NEF/RAF/ORW/RW2 等）：两端均使用同目录 `<RAW文件名>.xmp`，`--target auto` 生成的 sidecar 双端通用。
- DNG：Lightroom Classic 把 XMP 嵌入 DNG 本身，不读 `.xmp` sidecar；Camera Raw 默认也写入 DNG 本身（仅首选项改为 sidecar 存储时可读）。技能默认跳过 DNG 并在报告返回 `dng_skipped` / `dng_note`；仅 `--include-dng` 强制生成 sidecar（只适用 Camera Raw sidecar 场景），绝不以嵌入方式修改 DNG。
- 技能不创建、不修改、不删除 Lightroom Classic 15.0+ 可能生成的 `.acr` sidecar（重型蒙版/AI 数据）。

## 预设

`Polished Portrait.xmp` 属于 Adobe 安装资产，不随本技能分发。`--preset auto` 的行为是：

1. 解析 `精美人像`、`Polished Portrait` 或 `polished` 别名。
2. 搜索环境变量指定的目录以及标准 Camera Raw 设置目录；`--target auto` / `lightroom-classic` 还会搜索 Lightroom Classic 旧 `Develop Presets` / `Settings` 目录（`LIGHTROOM_PRESET_ROOTS` 可追加）。
3. 找到安装预设时进行合并。
4. 找不到时使用内置 Adobe Standard 基础 XMP，并报告 `preset_state=not_found_fallback`。

必须使用人像预设时，应明确传入 `--preset "Polished Portrait"`，或使用 `--preset /path/to/preset.xmp` 指向受控副本。

## 版本元数据

无外部依赖的内置基础 XMP 使用 `crs:Version="16.0"` 和 `crs:ProcessVersion="11.0"`，推荐基线为 Camera Raw 13+ / Photoshop 2021+ / Lightroom Classic 10+。合并预设时会保留预设自身的版本元数据。旧版或特定版本应通过 `--template` 传入该版本导出的空白 XMP，不要直接手改版本号。详见 `references/compatibility.md`。

## 参考 sidecar

内置参考模板位于 `assets/adobe-standard-upright-off.xmp`。它包含默认配置文件（`Adobe Standard`）、Upright 关闭字段、处理参数和端点保护曲线。它不是 Adobe `Polished Portrait` 预设，也不包含 Adobe 预设蒙版，双端均可读取并原样保留配置文件。

## 动态文本调整

`references/parameter-catalog.json` 是机器可读参数目录（含两端术语别名与 `compat_overrides`），`references/参数调整说明书.md` 是中文说明书。`adjust` 只修改请求中明确列出的字段，不会重新套用基线。Lightroom 中文术语（去朦胧、白色色阶、黑色色阶、曝光度、裁剪后暗角、粗糙度、锐化量）已并入别名表。

## 不可违反的约定

- 原始 RAW 文件是唯一权威数据。sidecar 必须保存在 RAW 同目录并使用 `<RAW文件名>.xmp`；不得修改原始文件，也不得为 DNG 等嵌入型格式改写原文件。
- Lightroom Classic 以目录数据库为权威：外部修改只在“从文件读取元数据”时进入目录，且会覆盖目录现有设置；不要在 Lightroom 正在使用该批照片时批量改写 sidecar。
- 只写两端共享的标量字段；单端专有结构化内容（蒙版、AI 蒙版、修复、点曲线等）使用各自版本的原生预设，不通过文本参数伪造。
