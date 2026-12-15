---
name: ps-skill
description: 通过无损 XMP sidecar 批量调整 Camera Raw 原始照片，同时适配 Photoshop 内置 Camera Raw 与 Lightroom Classic；支持把中文/英文文本或 JSON 转换为两端共享的 crs: 参数，默认不导出图片。
---

# PS 技能（Camera Raw × Lightroom Classic 双端）

本技能用于跨平台批量调整 Camera Raw 原始照片，包含两种工作模式：

1. **基线模式（`apply`）**：创建推荐基础配置，包括 `Adobe Standard`、关闭 Upright、Auto、降噪、光学矫正和直方图保护曲线。
2. **动态模式（`adjust`）**：只修改调用方明确指定的参数，不重新套用固定数值，也不会重置未提及的字段。

整个流程不会修改、移动、重命名、删除或导出原始 RAW 文件。除非用户明确要求调用可选导出扩展，否则不要生成 JPEG/TIFF。

## 双端适配

Camera Raw（Photoshop 内置 ACR）与 Lightroom Classic 共用同一套 Camera Raw 渲染引擎和 `crs:` XMP 命名空间：全局标量参数（基本、曲线、细节、混色器、颜色分级、效果、光学、几何、校准、裁剪）字段完全一致，可直接复用同一份 sidecar 与同一套 `key`。差异只在边界处处理：

| 目标 `--target` | 适用 | 写入/生效路径 | 关键限制 |
| --- | --- | --- | --- |
| `auto`（默认） | ACR + Lightroom Classic | 只写两端共享的根级 `crs:` 标量字段，双端均可读 | 不写任何单端专有结构；`AutoTone` 的 Lightroom 语义见下 |
| `camera-raw` | Photoshop 内置 Camera Raw / Bridge | 打开 RAW 自动读同目录 `<文件名>.xmp`；对话框点“完成/存储”回写 | Camera Raw 滤镜（滤镜 > Camera Raw 滤镜）作用于像素图层，不读 RAW sidecar |
| `lightroom-classic` | Lightroom Classic 本地目录 | 导入时自动读 sidecar；已导入照片须执行“元数据 > 从文件读取元数据”；目录 `.lrcat` 为权威来源，需另开“自动将更改写入 XMP”或手动保存元数据 | DNG 不读 `.xmp` sidecar；外部 sidecar 不会自动重读；冲突时读元数据会覆盖目录内设置 |

- **不支持 Lightroom 云端版**（desktop 云目录 / mobile / web）作为 sidecar 写入目标：云端编辑不进本地 sidecar；桌面版仅“本地 / Local”标签页读写 sidecar 且能力有限。需要批量 sidecar 交付时改用 Lightroom Classic，或在 Lightroom 中导入 XMP 预设后手动应用。`--target lightroom-cloud` 会直接报错说明。
- 完整差异矩阵（参数、术语、操作路径、限制）运行：`python3 scripts/psraw.py targets` 或 `targets --json`；机器可读数据在 `references/parameter-catalog.json` 的 `targets` / `target_differences` / `compat_overrides` 节点。

### Lightroom 术语别名（已并入参数目录，无需改 key）

| Camera Raw 中文 | Lightroom Classic 中文 | 统一 key / XMP |
| --- | --- | --- |
| 去除薄雾 / 去薄雾 | 去朦胧 | `dehaze` / `crs:Dehaze` |
| 白色 / 黑色 | 白色色阶 / 黑色色阶 | `whites` / `blacks` → `crs:Whites2012` / `crs:Blacks2012` |
| 曝光 | 曝光度 | `exposure` / `crs:Exposure2012` |
| 裁剪后晕影 | 裁剪后暗角 | `post_crop_vignette_*` / `crs:PostCropVignette*` |
| 颗粒频率（新版亦称粗糙度） | 粗糙度 | `grain_frequency` / `crs:GrainFrequency` |
| 锐化 | 锐化量 | `sharpness` / `crs:Sharpness` |
| 几何面板 Upright | 变换面板 Upright | `perspective_upright` / `crs:PerspectiveUpright` |
| 光学面板 | 镜头校正面板 | `lens_profile_*` / `auto_lateral_ca` / `defringe_*` |

## 根据文本动态调整

当用户或其他工具使用自然语言描述调整需求时，不要映射到固定预设。应按以下流程执行：

1. 读取 `references/parameter-catalog.json`，或运行 `python3 scripts/psraw.py parameters --json`。
2. 将每个调整项目解析为标准的 `key`、XMP 字段、类型和合法范围。Catalog 同时收录 Camera Raw 与 Lightroom Classic 中文别名（见上表）。
3. 判断数值是绝对值还是相对值：
   - “设置为 / 调整到 / set to”表示绝对值。
   - “提高 / 增加 / 降低 / 减少 / 去除”表示相对值。
   - 如果语义含糊，优先生成明确的 JSON 调整文件，不要猜测。
4. 将需求转换为调整规格，结构定义见 `references/adjustment-spec.schema.json`。
5. 先运行 `adjust --dry-run` 检查结果，再运行不带 `--dry-run` 的同一命令写入。
6. 用户要求校验，或 sidecar 是新建时，运行 `inspect --json`。

```bash
python3 scripts/psraw.py parameters --json
python3 scripts/psraw.py parameters --search "高光"
python3 scripts/psraw.py targets

python3 scripts/psraw.py adjust \
  --folder "<RAW目录>" \
  --dry-run \
  --set exposure=0.5 \
  --set highlights=-20 \
  --set shadows=+30

python3 scripts/psraw.py adjust \
  --folder "<RAW目录>" \
  --set auto_tone=false \
  --set white_balance=Custom \
  --set temperature=5600 \
  --set tint=+8

# Lightroom Classic 常用术语可直接写进 --instruction（映射到同一批 key）
python3 scripts/psraw.py adjust \
  --folder "<RAW目录>" \
  --target lightroom-classic \
  --instruction "曝光度提高0.3，去除朦胧20，白色色阶设为-10，裁剪后暗角设为-15"
```

机器之间调用时，建议使用 JSON 文件：

```json
{
  "changes": {
    "exposure": {"delta": 0.5},
    "highlights": {"delta": -20},
    "shadows": {"delta": 30},
    "vibrance": {"value": 15}
  }
}
```

```bash
python3 scripts/psraw.py adjust --folder "<RAW目录>" --spec changes.json
```

## 基线调整流程

只有需要创建完整基线或补齐缺失的 sidecar 时才使用 `apply`：

```bash
python3 scripts/psraw.py plan --folder "<RAW目录>" --target lightroom-classic --json
python3 scripts/psraw.py apply --folder "<RAW目录>" --dry-run
python3 scripts/psraw.py apply --folder "<RAW目录>"                 # 安全：跳过已有 sidecar
python3 scripts/psraw.py apply --folder "<RAW目录>" --overwrite     # 仅在用户明确授权时使用
python3 scripts/psraw.py apply --folder "<RAW目录>" --preset none --template "<目标版本XMP>"
python3 scripts/psraw.py inspect --folder "<RAW目录>" --json
```

`--target` 对 `plan` / `apply` / `inspect` / `adjust` / `open` 均有效，默认 `auto`。目标差异只在上述边界行为：预设搜索目录（Lightroom Classic 额外搜索旧 `Develop Presets` / `Settings`）、DNG 跳过提示、以及报告中的操作路径与告警。

基线默认值（两端共享字段）：

- 相机配置文件：`Adobe Standard`（Camera Raw 与 Lightroom Classic 均原生支持，双端统一默认；避免 Lightroom Classic 在 `Adobe Color` 不可用时回退 `Adobe Standard` 并写入 `crs:MissingCameraProfile` 造成回写差异；`Adobe Color` 仅在确认两端版本与 profile 一致时手动用 `--profile` 指定）
- 几何：`关闭`；`crs:PerspectiveUpright="0"`，所有 `Perspective*` 变换归零
- 编辑：Auto（`crs:AutoTone="True"`，Camera Raw 原生持久开关）
- 白平衡：`原照设置 / As Shot`
- 明亮度降噪：`50`
- 配置文件矫正：开启
- 删除色差：开启
- 预设：安装存在时使用 `精美人像 / Polished Portrait`
- 端点保护曲线：`0→5`、`32→30`、`128→130`、`220→207`、`245→227`、`255→242`
- DNG 默认跳过（见下）

## 操作规则

- `adjust` 只能修改明确指定的字段，绝不能把其他字段重置为默认值。
- `apply` 默认跳过已有 sidecar。只有用户明确授权时才能使用 `--overwrite`。
- 使用预设或 `--template` 时，应保留其版本元数据。旧版或特定 Camera Raw / Lightroom 版本应使用该版本导出的空白 XMP，不要随意猜测版本号。
- 如果请求的参数不在参数目录中，应明确报告“不支持”，不要自行发明 XMP 字段。
- 局部蒙版、AI 蒙版、修复画笔和点曲线 XML 不支持通过简单标量文本调整。此类内容应使用对应版本的预设：Camera Raw 将其存入 XMP 的结构化节点；Lightroom Classic 15.0+ 会把重型蒙版/AI 数据写入额外的同名 `.acr` sidecar，技能不创建、不修改、不删除 `.acr`；此类内容两端不能靠同一简单 sidecar 互换。
- **DNG 边界**：Lightroom Classic 把 XMP 嵌入 DNG/TIFF/JPEG/PSD 文件本身，不读取 DNG 的独立 `.xmp` sidecar；Camera Raw 默认也把设置写入 DNG 本身（仅首选项改为 sidecar 存储时才读 `.xmp`）。为守住“不改原始 RAW”的底线，`plan` / `apply` / `adjust` / `inspect` / `open` 默认跳过 DNG 并在报告中给出 `dng_skipped` 与 `dng_note`；只有明确 `--include-dng`（仅 Camera Raw sidecar 场景）才生成 sidecar。不要擅自改写 DNG 嵌入 XMP。
- **`crs:AutoTone` 边界**：Camera Raw 是持久自动调整开关；Lightroom Classic 无等价持久字段，其“自动”是一次性计算并写入滑块的动作，sidecar 中的 `AutoTone` 可能被忽略或被当作一次自动步骤。需要 Lightroom 端确定性结果时，显式写曝光/高光/阴影/白色/黑色滑块，或用 `--no-auto` / `adjust --set auto_tone=false` 关闭。
- **Lightroom Classic 回读**：目录数据库（`.lrcat`）是权威来源。新照片导入时读取 sidecar；已导入照片须执行“图库/修改照片 > 元数据 > 从文件读取元数据”，且目录已有编辑时会覆盖目录内设置，执行前先确认冲突方向；关闭 Lightroom 或确认其未开启“自动将更改写入 XMP”以免回写覆盖外部修改。
- **版本说明**见 `references/compatibility.md`，平台与预设目录见 `references/platforms.md`，设置字段见 `references/settings.md`，中文说明书见 `references/参数调整说明书.md`。
- 核心流程不渲染图片。Linux 可运行 `plan`、`apply`、`inspect`、`parameters`、`adjust`、`targets`，但不能原生运行 Camera Raw / Lightroom。

便捷启动器：

- macOS/Linux：`./scripts/psraw.sh ...`
- Windows：`.\scripts\psraw.ps1 ...`

## 可选导出扩展

导出功能独立放在 `extensions/export/`，且只驱动 Photoshop Camera Raw 的图形界面存储。仅调整参数时不得调用该扩展。只有用户明确要求渲染或保存 JPEG/TIFF 时，才读取 `extensions/export/README.md`。Lightroom Classic 请使用自身的“文件 > 导出”流程，导出扩展不适用于 Lightroom。

修改代码后请运行 `python3 scripts/psraw_selftest.py`。
