# DIT 工作站

> 面向影视 / 摄影数据管理的原生桌面应用 —— 从素材导入、安全备份、RAW 提取到场记与报告交付的一站式 DIT 工作流

DIT 工作站基于 PySide6 构建原生桌面界面，用 SQLite 做本地持久化，覆盖媒体导入、多目标校验备份、断点续传与增量备份、ASC MHL v2 交接、RAW 提取、场记、素材库、存储卡自动化、KIOSK 跟机模式、项目模板 / 归档恢复与 PDF / CSV 报告。全部数据留在本机，不依赖服务端。

**版本**：默认 `alpha.YYYYMMDD`（模块导入当天本地日期）；构建时可用环境变量 `DIT_BUILD_VERSION` 覆盖。版本号显示在窗口标题与「帮助 → 关于 DIT 工作站」，**不在状态栏**显示。

---

## 目录

- [功能范围](#功能范围)
- [两种使用场景](#两种使用场景)
- [技术栈与依赖](#技术栈与依赖)
- [项目结构](#项目结构)
- [安装与运行](#安装与运行)
- [配置与参数](#配置与参数)
- [主要操作流程](#主要操作流程)
- [输入输出与数据存储](#输入输出与数据存储)
- [异常处理与数据安全](#异常处理与数据安全)
- [架构说明](#架构说明)
- [测试](#测试)
- [打包与发布](#打包与发布)
- [限制与已知约束](#限制与已知约束)
- [文档](#文档)

---

## 功能范围

左侧导航按 SOP 顺序分为两组、共 **5 项**（专业版完整显示；普通版只保留首页 / 导入 / 备份，见下节）。导航可折叠（宽度 220px / 64px，窗口宽 <1100px 自动折叠，手动折叠状态持久化到 QSettings）；窗口最小 1024×720，默认 1400×900。

| 分组 | 导航项 | 核心能力 |
|------|--------|----------|
| 工作台 | 项目概览 | 统计卡（已导入素材 / 已备份素材 / 拍摄日志数[专业版] / 素材总大小）、SOP「下一步」提示与快捷入口、最近 5 条操作（专业版）；顶部选择器提供工作区/项目新建、编辑、删除；专业版顶部「项目」菜单提供从模板新建项目 / 归档当前项目 / 恢复项目 / 保存当前项目为模板；普通版「首页」隐藏日志/报告/模板/归档/最近操作入口并内嵌素材检索视图 |
| 工作流 | 媒体导入 | 扫描图片 / 视频 / RAW，递归与按时间筛选，缩略图预览，勾选导入，校验和，引用或复制到工作区（目标目录默认 `<工作区路径>/<项目名>/`），关联拍摄日志（专业版），同名冲突确认，后台进度 / 取消 |
| 工作流 | 数据备份 | 多目标并行拷贝、XXHash64 / MD5 校验、拷贝后验证、增量备份、断点续传与失败重试、源卡复读校验、空间与 FAT32 单文件 >4GiB 预检、备份方案模板、数据安全概览与容量趋势、ASC MHL v2 导出 / 导入校验、从备份恢复素材 |
| 工作流 | RAW 提取 | 按 JPG 文件名主干（NFC 归一 + 大小写不敏感）匹配 RAW 并提取到输出目录，可校验完整性、提取后自动入库并继承原 JPG 的 `log_id` |
| 工作流 | 素材库 | 「素材」标签页：筛选、分页列表、拍摄时间线、详情（EXIF / 视频元数据 / 缩略图）、评级、标签备注与 XMP sidecar 同步、丢失检测 / 重新链接 / 清理、批量评级与删除、CSV 导出、跨项目查重、保存搜索；「场记」标签页（专业版）：场景 / 镜头 / 镜次管理、素材关联与 CSV 导入导出 |

**不在一级导航的入口**（工作台动作 / 菜单 / 对话框）：

- **报告生成**（专业版）：从「项目概览 → ④ 生成报告」或命令面板打开 `ReportDialog`，支持「数据备份报告」「素材统计报告」两种 PDF；操作审计报表在「设置 → 日志查看器… → 操作日志 → 导出 PDF」生成。
- **设置菜单**：设置…（`Ctrl+,`，保持在设置菜单栏）、回收站…（仅专业版）、日志查看器…、任务中心…（仅专业版）、KIOSK 跟机模式…（仅专业版）、退出 DIT 工作站。macOS 上「关于」与「退出」按原生菜单角色进入应用菜单，「设置…」使用 `NoRole` 保留在设置菜单栏。
- **帮助菜单**：用户手册（渲染 `docs/用户手册.md`）、重新启动新手向导（`Ctrl+Shift+H`）、SOP 操作链说明（仅专业版）、快捷键大全、关于 DIT 工作站。
- **全局命令面板**（`Ctrl+K`）：导航跳转（5 个导航项，按当前模式过滤）、工作区 / 项目搜索、输入路径（文件管理器打开）或 URL（浏览器打开）直接运行；快速命令为「场记…」「生成报告…」「打开文件管理器…」「打开日志目录…」「打开设置…」，其中场记 / 报告在普通版自动隐藏。
- **存储卡自动化**（仅专业版）：插卡检测（Windows 可移动与固定卷、macOS `/Volumes`、Linux `/media /mnt /run/media`）、可配置 SOP 步骤（`import` / `backup` / `raw_extract` / `report`）、多卡指纹去重与队列、EXIF 相机品牌机型识别、擦除保护状态、post-ingest 钩子、KIOSK 跟机模式。

**已移除能力**：照片微调 / RAW 转 JPG、批量重命名及其模板 / 导航 / 命令 / 设置入口与 `ps_skill` 插件集成已在当前版本移除，两种模式下均不提供。

---

## 两种使用场景

在「设置 → 常规 → 使用场景 → 界面模式」切换，**立即生效**（不弹重启提示、不取消进行中的任务）；只调整界面入口、菜单、快捷键与命令面板可见性，不删除或迁移数据库、工作区、项目和素材。

| 模式 | 导航 | 说明 |
|------|------|------|
| 专业版（默认） | 5 项：项目概览 / 媒体导入 / 数据备份 / RAW 提取 / 素材库 | 完整工作流：4 张统计卡、场记标签页与素材评级、报告生成、项目模板、归档 / 恢复、最近操作、回收站、任务中心、存储卡自动化、KIOSK；命令面板与快捷键展示全部可用入口 |
| 普通版（个人版） | 3 项：首页 / 导入 / 备份 | 面向个人的「导入 → 备份 → 查找素材」主线：首页内嵌素材概览与检索（复用素材检索视图并隐藏其选择器；隐藏场记标签、评级筛选 / 批量评级与相关入口）；导入页保留校验、复制与 RAW 提取（RAW 提取从导入页按钮打开对话框）；备份页沿用与专业版一致的完整界面与能力；隐藏项目菜单、模板 / 归档恢复、报告入口、回收站、任务中心、KIOSK、存储卡自动化配置项与专业 SOP 引导 |

兼容旧配置：`usage_mode` 为 `minimal` 或 `personal` 时按「普通版（个人版）」处理；缺失或未知值回退专业版。配置持久化在 `settings.json` 的 `app_config.usage_mode`。

---

## 技术栈与依赖

| 技术 | 版本 / 说明 |
|------|-------------|
| Python | 3.11+（CI 固定 3.11；本机验证环境 3.13.9） |
| PySide6 | 6.11.1（Essentials / Addons / shiboken6） |
| SQLite | 标准库内置；默认 WAL，外键约束开启、busy_timeout 5s、线程级连接池；网络盘 / 云同步目录自动降级为 DELETE 日志模式；FTS5 不可用时回退 LIKE |
| xxhash | 3.8.1（XXHash64 校验） |
| Pillow | 12.3.0（图像解码 / 缩略图） |
| ExifRead | 3.5.1（EXIF 读取主路径，Pillow 兜底） |
| pymediainfo | 6.1.0（视频元数据，需系统 MediaInfo 动态库） |
| reportlab | 5.0.0（PDF 报告） |
| rawpy | ≥0.21.0（RAW 内嵌预览 / 主图尺寸兜底，正式构建必需） |
| av (PyAV) | ≥14.0.0（视频抽帧，正式构建必需） |
| PyInstaller | 6.21.0（原生打包） |
| 质量工具 | pytest 9.1.1、ruff 0.16.3、pyright（CI 安装并执行） |

**系统级依赖与运行环境**：

- **MediaInfo**：正式 macOS / Windows 打包必须可找到动态库（macOS `brew install mediainfo`；Windows 安装 MediaInfo 或设置 `MEDIAINFO_DLL`），spec 会随包分发；缺失时打包脚本直接失败。视频元数据读取依赖它。
- **ffmpeg**：可选。视频缩略图按「ffmpeg 抽第 1 秒帧 → macOS QuickLook `qlmanage` → PyAV」回退；全部失败时显示占位图。打包态 macOS 启动时会自动把 Homebrew 常见目录（`/opt/homebrew/bin`、`/usr/local/bin` 等）补入 `PATH`。
- **中文字体**：PDF 报告优先使用系统中文字体（常见路径 + 字体目录动态查找），均未命中时回退 ReportLab 内置 CID 字体 `STSong-Light`（不嵌入字体）。
- **跨平台文件选择**：视图层统一通过 `pick_directory` / `pick_open_file` / `pick_save_file`；打包态使用非原生对话框，保存 / 打开默认定位到用户「文档」目录（Windows 经 `SHGetKnownFolderPath` 获取已知文件夹，macOS / Linux 为 `~/Documents`，Linux 支持 `XDG_DOCUMENTS_DIR`）。
- **Windows 文件管理器定位**：`open_in_file_manager` 对文件优先调用 `SHOpenFolderAndSelectItems`，失败回退 `explorer /select,<file>`。
- `build/make_license.py` 是卖家侧离线激活码签发工具（依赖 `cryptography`，不写入 `requirements.txt`），当前应用运行时代码未包含对应校验模块，不参与运行。

---

## 项目结构

```
DIT_tools/
├── README.md                    本文件
├── requirements.txt             依赖清单
├── pyrightconfig.json / ruff.toml
├── data/                        开发态数据库与运行时配置（gitignore）
├── build/
│   ├── build_macos.sh           macOS 打包（.app + .dmg）
│   ├── build_windows.bat        Windows 打包（.exe）
│   ├── DITWorkstation.spec      PyInstaller 配置
│   ├── DITWorkstation.manifest  Windows longPathAware 清单
│   ├── DITWorkstation.entitlements.plist
│   ├── benchmark_database_workloads.py   独立数据库基准
│   └── make_license.py          卖家侧激活码签发工具（未接入运行时）
└── DITWorkstation/
    ├── DITWorkstation/          应用主包
    │   ├── main.py              入口（打包态补 macOS PATH、应用配置、首启向导）
    │   ├── App/                 配置 / 版本 / 会话上下文 / 导航 / 功能模式
    │   ├── Models/              dataclass 与枚举
    │   ├── Services/            业务服务 + repositories 仓储层
    │   ├── Utils/               common / scanner / workers（惰性导出避免拉起 UI）
    │   ├── ViewModels/          TaskViewModel 任务状态机
    │   ├── Views/               Qt 视图、Widgets、Styles/theme.py
    │   └── Plugins/             轻量插件注册表（当前无内建运行时插件）
    ├── DITWorkstationTests/     云端安全测试（test_*.py）+ local/ 本地素材测试
    ├── docs/                    用户手册 / CHANGELOG / 设计方案
    └── pytest.ini
```

---

## 安装与运行

```bash
cd /path/to/DIT_tools
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python DITWorkstation/DITWorkstation/main.py
```

- 首次启动且数据库中无任何项目时自动弹出首启向导：
  - 专业版：5 页（欢迎 → 创建工作区 → 创建项目 → SOP 操作链提示 → 完成）；
  - 普通版：4 页（欢迎 → 创建工作区 → 创建项目 → 完成，跳过 SOP 提示页并使用精简文案）。
  - 工作区目录可留空，填写时按本机路径规则校验（外来平台路径会提示并阻止）；完成后自动选中新工作区 / 项目并跳转到「媒体导入」。
- 开发态数据库位于仓库根 `data/dit_workstation.db`；`settings.json` 位于开发态 `data/`（打包态为用户数据目录），与数据库目录解耦。
- 已有数据时可通过顶部上下文栏或工作区 / 项目选择器切换当前上下文；`Ctrl+Shift+H` 或「帮助 → 重新启动新手向导…」可重新打开向导。

---

## 配置与参数

设置对话框固定标题「设置」，分为四个可滚动标签页：**常规 / 备份与校验 / 自动化 / 高级**。持久化设置写入固定位置 `settings.json` 的 `app_config` 段，与数据库目录解耦。

| 标签页 | 分组 / 配置项 | 默认值 / 说明 |
|--------|---------------|---------------|
| 常规 | 使用场景 → 界面模式 | `usage_mode = professional`；可切 `personal`，**立即生效**；旧值 `minimal/personal` 归一为普通版 |
| 常规 | 数据存储位置 | `db_dir`（数据库目录，强制绝对路径）、`report_dir`、`log_dir`、`thumbnail_cache_dir`；每项提供「更改…」「打开」；数据库目录变更会移动 `.db`/`-wal`/`-shm` 并提示重启 / 立即重启，其余目录立即生效；目标目录不可写时提示；选择网络盘 / 云同步目录给出 WAL 风险确认 |
| 常规 | 清理临时文件 | 删除日志文件（含轮转文件，显示数量与占用）、清理缩略图缓存 |
| 常规 | 最近路径 | 显示并清空所有「选择目录」最近记录（每分类最多 10 条） |
| 备份与校验 | 备份默认选项 | `verify_after_copy = True`（拷贝后默认验证完整性）；`verify_source_reread = False`（备份完成后复读源卡比对哈希，源读取时间翻倍；复读不一致会标记卡状态并警告） |
| 备份与校验 | 完整性校验 | `integrity_check_interval_hours = 0` 禁用；界面范围 1–2160 小时；`integrity_check_scope = all` 或 `backup`（仅校验创建过备份作业的项目）；结果写入「定期完整性校验」审计日志 |
| 自动化 | 存储卡 | `auto_detect_volume = True`（插卡自动跳转导入并预填扫描）、`skip_processed_cards = True`（内容指纹多卡去重，最多保留 50 个指纹 / 状态） |
| 自动化 | 存储卡自动化（仅专业版可见） | `auto_card_automation_enabled = False`；`auto_card_import = True` / `auto_card_backup = False`（SOP 步骤为空时的兼容开关）；`auto_card_steps` 可选 `import` / `backup` / `raw_extract` / `report`（按固定顺序执行）；`auto_card_project_id` / `auto_card_template_id`；`auto_card_raw_output_dir` / `auto_card_report_path`；`post_ingest_hook_command`（shell 钩子，超时 300s，失败仅记日志） |
| 高级 | 设置迁移 | 导出 / 导入 `settings.json`（导入按同名键深度合并 `app_config` 并保留其他设置，重启应用后生效；损坏文件隔离保留为 `settings.json.corrupt.<时间戳>`）；外来平台或无效路径配置会忽略并在 UI / 启动时提示，`db_dir` 必须为绝对路径 |

**程序内常量**（`AppConfig`，非全部在界面暴露）：`checksum_buffer_size` 4MB、`checksum_cache_size` 10000、`checksum_persistent_cache_size` 100000、`search_page_size` 500、`max_import_workers` 4、`saved_search_limit` 20、`operation_log_retention_days` 180、`task_history_limit_per_project` 200。注意 `max_parallel_copies`（默认 4）定义了但当前代码未使用——备份并行线程数实际等于本次备份目标数量。

**支持的文件扩展名**（`AppConfig`）：图片 `.jpg .jpeg .png .tiff .tif .bmp .gif .webp`；视频 `.mp4 .mov .mkv .avi .mxf .m4v .wmv .flv .webm`；RAW `.cr2 .cr3 .nef .arw .dng .orf .rw2 .raf .pef .srw`；音频 `.mp3 .wav .aac .flac .m4a .wma`（模型可识别，但导入界面目前仅扫描图片 / 视频 / RAW，无独立音频管理页面）。

**环境变量**：

| 变量 | 用途 |
|------|------|
| `DIT_BUILD_VERSION` | 覆盖应用版本号（默认 `alpha.YYYYMMDD`） |
| `XDG_DOCUMENTS_DIR` | Linux 下文档目录（用于报告默认输出与文件选择起始目录） |
| `MEDIAINFO_DLL` | Windows 构建时指定 MediaInfo.dll |
| `DIT_EXIF_FIXTURE_ROOT` / `DIT_EXIF_WORK_ROOT` / `DIT_RAW_ROOT` / `DIT_RAW_WORK_ROOT` | 本地真实素材测试目录 |
| `DIT_EXIF_FULL_SCAN` / `DIT_RAW_FULL_SCAN` | 显式开启本地全量真实素材扫描 |
| `DIT_EVENT` / `DIT_SOURCE_PATH` / `DIT_PROJECT_ID` / `DIT_RESULT` 等 `DIT_*` | post-ingest 钩子运行时注入的上下文（`DIT_EVENT=post_ingest`，`DIT_RESULT` 为包含步骤结果的 JSON 摘要） |

---

## 主要操作流程

1. **初始化**：首启向导创建工作区（可选物理目录）与项目 → 进入媒体导入。
2. **导入**：选择源目录 → 勾选递归与类型（图片 / 视频 / RAW）→ 扫描 → 可按时间筛选 / 全选 / 全不选 / 反选 → 勾选文件并在右侧预览缩略图 → 选择「计算校验和」「复制到工作区」「关联拍摄日志」（专业版）→ 开始导入。引用模式直接登记原路径；复制模式复制到 `<工作区>/<项目名>/`，若工作区未绑定目录可即时选择；目标同名会先提示，实际落盘由唯一命名避免覆盖已有文件（同名追加序号）；重复路径按项目查重跳过；Windows 非法 / 保留名与碰撞按 `sanitize_filename` 映射并追加序号，结果在日志与完成提示中显示；只读文件两平台统一补用户写权限。
3. **备份**：选择可选关联项目 → 选择源路径 → 添加一个或多个备份目标 → 选择算法（XXH64 / MD5）、是否拷贝后验证、是否增量备份、是否保存为方案模板 → 开始备份。启动前校验目标剩余空间与 FAT32 单文件大小（>4GiB 拒绝），并检测同名文件冲突；拷贝先写同卷临时文件，校验通过后原子替换，失败保留旧目标并清理半成品；逐文件计算校验和，支持断点续传、失败重试、源卡复读；完成后关联项目时自动登记源素材并回写 `backup_locations`。
4. **交接**：备份完成后导出 ASC MHL v2 XML（`<ascmhl version="2.0">`）；收到外部清单时用「导入 MHL 校验」选择 MHL 文件与素材根目录逐文件核对（支持 NFC / NFD 与大小写差异定位，汇总一致 / 不一致 / 缺失 / 跳过）。
5. **RAW 提取**：选择筛选后的 JPG 文件夹、RAW 源文件夹、输出目录 → 扫描匹配（按文件主干 NFC + 大小写不敏感）→ 提取并可选校验及完成后自动入库（继承原 JPG 的 `log_id`）；提取结果支持取消、输出文件名安全化与防重名。
6. **场记（专业版）**：素材库 → 场记标签页填写场景 / 镜头 / 镜次、描述、摄影机、镜头、ISO、光圈、快门、备注，可关联素材或从代表素材填充 EXIF；支持 CSV 导入导出（业务键 `scene+shot+take`，已存在默认更新），素材库素材页引用其关联。
7. **复核与交付**：素材库筛选 / 详情 / 评级 / 标签备注（自动同步 XMP sidecar）/ 时间线；丢失素材可预览选择候选路径重新链接或清理数据库记录；可导出 CSV、跨项目查重、保存搜索 / 智能集合；专业版可生成备份报告、素材统计报告、归档项目、恢复项目或从回收站恢复软删除记录；备份页可校验已有备份或从备份恢复素材到目标目录。

**恢复类操作**：

- 删除素材 / 项目进入回收站保留 **30 天**，「设置 → 回收站…」可恢复选中项或全部；仅删除数据库记录，不删磁盘源文件。
- 备份历史中选中的失败作业可「重试失败文件」只补拷失败列表；重试复用已持久化快照，不重新全量扫描源（除非快照缺失）。
- 项目归档 zip 可在当前工作区恢复为新项目（重名自动追加时间戳后缀）；归档内的外来平台 `base_path` 会被忽略并在结果提示中告警。
- 从备份恢复素材向导：选择项目 → 可选备份来源位置 → 选择目标目录 → 可选校验和验证；目标已存在且校验一致跳过，不一致记为冲突（不覆盖）。

---

## 输入输出与数据存储

**主要输入**：存储卡 / 本地目录中的图片、视频、RAW；外部 MHL 清单（ASC MHL 或 `<hashlist>`）；拍摄日志 CSV（英文列头或中文别名）；项目归档 zip；`settings.json`；现有备份目录。

**主要输出**：SQLite 数据库、工作区素材副本、ASC MHL v2 XML、PDF 报告、CSV 清单（素材清单 / 拍摄日志 / 操作审计 / 场记模板）、项目归档 zip、缩略图 PNG 缓存、XMP sidecar、日志。CSV 写出统一 `utf-8-sig`（带 BOM）；CSV 读取自动识别 BOM / UTF-8 / UTF-16 / UTF-32 / GB18030 / GBK / Big5 / CP1252。

**数据目录**：

| 用途 | 开发态 | 打包后 macOS | 打包后 Windows | 打包后 Linux |
|------|--------|--------------|----------------|--------------|
| 数据库 / `settings.json` | 仓库 `data/` | `~/Library/Application Support/DITWorkstation/` | `%APPDATA%\DITWorkstation\` | `~/.local/share/DITWorkstation/` |
| 报告默认输出 | `~/Documents/DIT_Reports/` | 同左（Windows 取系统「文档」已知文件夹） | 同左 | 同左（支持 `XDG_DOCUMENTS_DIR`） |
| 日志 | `~/.dit_workstation/logs/` | 同左 | 同左 | 同左 |
| 缩略图 | `data/thumbnails/` | 数据库目录下 `thumbnails/` | 同左 | 同左 |

默认数据 / 设置目录不可写时依次回退到 `~/.ditworkstation/`、系统临时目录 `DITWorkstation/`；报告目录不可写时采用同样回退；日志目录不可用时仍可运行并只输出控制台日志。日志使用 `RotatingFileHandler`（单文件 5MB，保留 10 个轮转文件）。文件选择对话框默认定位到用户「文档」目录。

**数据库**：SQLite，默认 WAL 日志模式（网络盘 / 云同步目录自动降级为 DELETE 并记录风险告警），外键约束开启、`busy_timeout=5000`、线程级连接池；版本化迁移 `PRAGMA user_version`（当前 **v11**，v1–v11 幂等），旧库升级前自动生成 `*.pre-migration.bak`；**15 张业务表 + 1 张 FTS5 虚拟表（`media_assets_fts`，系统不支持时回退 LIKE）+ 24 个显式索引**：

`workspaces`、`projects`、`shots`、`shooting_logs`、`media_assets`、`asset_tags`、`backup_jobs`、`task_history`、`operation_logs`、`recycle_bin`、`project_templates`、`backup_templates`、`checksum_cache`、`storage_health_snapshots`、`saved_searches`。

启动 / 迁移时还会清理过期回收站记录、把旧 `projects.workspace_id IS NULL` 项目归入 `default` 默认工作区，并把上次异常退出遗留的 `running` 备份作业转为可重试状态（未完成文件写入失败列表）。

---

## 异常处理与数据安全

- **槽函数异常安全**：`safe_slot` 装饰器按异常类型给出友好提示，并提供「复制错误详情」按钮；macOS 权限错误额外附带 TCC 授权指引（系统设置 → 隐私与安全性 → 文件与文件夹 / 完全磁盘访问权限）。后台线程错误统一经 `format_exception_message` 格式化。
- **后台任务**：导入使用 `ThreadPoolExecutor`（`max_import_workers=4`）；`WorkerThread` / `TaskViewModel` 统一状态机（idle / running / cancelling / cancelled / completed / failed / recoverable），支持进度、取消与任务历史持久化；关闭窗口时若有任务运行会先确认并等待（最多 5 秒），避免强杀线程导致写半截。
- **备份**：启动前空间与 FAT32 单文件 >4GiB 预检；源 / 目标同卷临时 staging 原子替换；拷贝后验证（哈希一致才替换）；失败文件记录 + 断点续传 + 失败重试；增量备份基于最近成功快照的 size / mtime 跳过未变化文件；源卡复读不一致会记录 `source_reread_mismatches` 并把卡状态标记为失败；拒绝目标位于源目录内、拒绝符号链接目标或与源相同的路径。
- **文件名与路径安全**：`sanitize_filename` 清理 Windows 非法字符、保留设备名（CON / PRN / AUX / NUL / COM1-9 / LPT1-9 等）、控制字符与结尾空格 / 点，按 UTF-8 字节截断并统一 NFC；备份目标路径逐段净化并对同一作业内碰撞追加 `_1` 等序号，映射写入快照并在 UI / 日志 / 备份报告中提示；导入复制同样净化并处理碰撞；复制 / 恢复 / 归档恢复后两平台补用户写权限；`portable_relative_path` / `contained_path` 拒绝绝对路径、`..`、保留名与符号链接越界；`path_key` 在 Windows 使用 `normcase` 做大小写不敏感匹配；`_is_path_under` 使用 `normalize_name_key`。
- **存储卡擦除保护**：按内容指纹（关键目录名 + 顶层媒体文件名采样，SHA-256 前 24 位）维护 `verified` / `pending` / `failed` 状态，最多保留 50 张卡；仅 `verified` 表示可安全格式化，插卡时状态栏显示警告。
- **归档恢复**：校验 zip 成员路径（拒绝绝对、父目录跳转、保留名、NUL）、单文件 50GiB / 总量 200GiB 上限、成员规范化重名、符号链接越界；先写临时目录、校验通过后再移入目标，失败清理已落盘文件；恢复的 `base_path` 经 `local_path` 校验，外来平台路径忽略并写入结果 warnings。
- **软删除与回收站**：素材 / 项目软删除进回收站保留 30 天，可恢复元数据快照；「清理丢失素材」仅删除数据库中文件已丢失的记录，不删除任何磁盘文件；备份失败只清理临时 / 半成品文件。
- **校验和缓存**：进程内 LRU（10000 条）+ SQLite 持久化（100000 条），按路径 + 大小 + 纳秒 mtime + 算法校验；完整性验证 / 回读校验强制绕过缓存读取真实内容，避免粗粒度文件系统 mtime 造成漏报。
- **设置与跨平台**：`settings.json` 原子替换写入，损坏文件隔离保留并回退默认；导入 / 启动时路径配置经 `local_path` 校验，外来平台路径忽略并提示，`db_dir` 强制绝对路径；数据库路径在网络盘 / 同步目录时自动禁用 WAL；MHL 生成 / 解析 / 校验统一 NFC / NFD；RAW 匹配与扫描使用统一 `scan_files` 跳过隐藏 / 系统项并避免大小写不敏感文件系统重复；`SHGetKnownFolderPath` / `SHOpenFolderAndSelectItems` 提升 Windows 兼容性；临时 SVG 按内容哈希命名避免共享临时目录冲突。

---

## 架构说明

分层：`App（配置 / 会话 / 导航 / 模式）→ Models（dataclass + Enum）→ Services（业务 + repositories）→ ViewModels（任务状态）→ Views（Qt UI）→ Utils（工具 / 扫描 / 线程）`。

- 共享单例：`get_db_service()` / `get_checksum_service()` / `get_metadata_service()` / `get_thumbnail_service()` / `get_report_service()` / `get_asset_relink_service()`，双重检查锁。
- `EventBus` 广播 `assets_changed` / `logs_changed` / `projects_changed` / `workspaces_changed` / `all`，视图按需刷新；会话上下文维护当前工作区 / 项目并在切换时广播。
- `NAV_ITEMS` / `NAV_GROUPS` 是导航单一事实源；`get_nav_index()` 按当前激活列表返回索引（未激活返回 `None`）；视图按需惰性实例化，模式热切换复用已创建视图容器。
- 数据库门面 `DatabaseService` 下接 10 个仓储类（工作区 / 项目 / 模板 / 日志 / 素材 / 回收站 / 备份作业 / 任务 / 校验和缓存 / 保存搜索）。
- 内建插件注册表 `Plugins/registry.py` 提供轻量元数据登记 API（`PluginSpec` / `register_plugin` / `get_plugin` / `get_plugins`），当前无内建运行时插件；不自动加载任意第三方代码。
- 主题：`Views/Styles/theme.py` 定义浅色 / 深色两套调色板与 QSS 构建函数；当前启动默认浅色，未在界面暴露主题切换入口；QSS 使用临时 SVG 文件按内容哈希命名。

---

## 测试

测试按环境分为两类，`pytest.ini` 注册 `ci` / `local_only` / `requires_local_media` / `full_library_scan` 四个 marker 并启用 `--strict-markers`：

| 分类 | 位置 | 当前用例数 | 云端流水线 |
|------|------|-----------|------------|
| 云端安全 | `DITWorkstationTests/test_*.py` | 541（合成数据 / mock / 临时目录 / offscreen Qt） | 执行 |
| 本地专属 | `DITWorkstationTests/local/` | 22（本机真实 JPG / RAW 回归与全量扫描，缺素材 / 条件不满足时跳过） | 不收集、不触发 |

三重排除：`conftest.py` 在检测到 `CI` / `GITHUB_ACTIONS` 时从收集阶段忽略 `local/`（`collect_ignore` + `pytest_ignore_collect` + `pytest_collection_modifyitems`）；CI workflow 与打包脚本再显式传入 `--ignore=DITWorkstationTests/local -m "not local_only"`。

```bash
cd DITWorkstation
# 云端安全测试（本机 macOS / Python 3.13.9 实测 2026-12-18：541 passed）
QT_QPA_PLATFORM=offscreen pytest DITWorkstationTests/ --ignore=DITWorkstationTests/local -m "not local_only" -v
# 全量（云端安全 + 本地专属，收集 563 项）
pytest DITWorkstationTests/ -v
# 本地真实素材回归（缺素材时自动跳过；全量扫描需显式开启）
pytest DITWorkstationTests/local -q
DIT_EXIF_FULL_SCAN=1 DIT_RAW_FULL_SCAN=1 pytest DITWorkstationTests/local -q
```

CI 门禁：Ubuntu 无头 Qt 跑 pytest（`--cov-fail-under=50`）+ Ruff `check` / `format --check` + Pyright；随后在 macOS / Windows 原生 runner 上分别 PyInstaller 打包与冒烟启动。无头测试不能替代原生 GUI、文件系统与外接存储卡验收。

**独立性能基准**（生成独立数据库，不改应用数据）：

```bash
python build/benchmark_database_workloads.py --assets 10000
python build/benchmark_database_workloads.py --assets 10000,50000,100000 --output-dir /tmp/dit-benchmarks
```

---

## 打包与发布

```bash
# macOS（需在 macOS 主机，安装 MediaInfo）
brew install mediainfo
bash build/build_macos.sh
# 产物：dist/DITWorkstation.app（onedir）+ dist/DITWorkstation.dmg（hdiutil 可用时）

# Windows（需在 Windows 主机，安装 MediaInfo 或设置 MEDIAINFO_DLL）
build\build_windows.bat
# 产物：dist\DITWorkstation.exe（onefile 单文件，含 longPathAware 清单）
```

脚本流程：环境 / 版本预检（Python 3.11+、MediaInfo）→ 创建 / 复用 venv（检测损坏的跨平台 venv）→ 安装依赖（`rawpy`、`av` 等正式依赖失败即中止）→ 运行云端安全测试门禁 → PyInstaller 打包 →（macOS）生成 DMG。macOS 使用 adhoc 签名 + entitlements（Hardened Runtime）；正式分发需 Developer ID 签名与公证（CI 中通过可选 Secrets 完成）。Windows 可选 PFX 代码签名。

PyInstaller 不支持交叉编译，需各平台原生构建；Linux 可源码运行，但 spec 有 Linux 分支、没有专用打包脚本，也未纳入 CI 打包验证。CI 在推送 `main` 时发布滚动 `nightly` 预发布，推送 `v*` 标签时发布正式 Release，只上传 `.dmg` 与 `.exe`（`.app` 是目录，作为 DMG 内容分发）。

---

## 限制与已知约束

- 版本号不在状态栏显示，仅在窗口标题与「关于」对话框。
- 深浅主题切换、启动时自动更新检查在代码中没有用户入口 / 实现（主题有双调色板基础设施但未暴露切换，自动更新相关逻辑不存在）。
- `AppConfig.max_parallel_copies` 未被使用；备份并行度等于本次目标数。
- 照片微调 / RAW 转 JPG、批量重命名与 `ps_skill` 插件集成已从当前版本移除（包括对应导航、命令、设置、服务与依赖）。
- 普通版不显示独立素材库导航、场记标签与评级控件、报告、模板、归档恢复、审计面板、SOP 引导、存储卡自动化、KIOSK、任务中心与回收站；备份页保留完整能力（含多目标备份、MHL 导出 / 导入、回拷、方案模板）。
- 命令面板与快捷键按模式动态过滤；普通版打开 RAW 提取通过导入页按钮弹出对话框。
- MHL 服务层提供按 `<目标>/.ascmhl/<名称>-<代数>-ascmhl.xml` 目录约定写入的函数，但界面「导出 MHL 校验清单」是让用户选择保存路径导出单个 XML，不自动写入 `.ascmhl` 目录 / 递增代数；界面也不提供 `.ascmhl` 自动发现。
- 视频元数据依赖 MediaInfo；缩略图依次尝试 ffmpeg / macOS QuickLook / PyAV；PDF 报告依赖系统中文字体（动态查找），缺失时回退 ReportLab CID 字体 `STSong-Light`（不嵌入字体）。
- 导入界面目前仅扫描图片 / 视频 / RAW；音频扩展名仅在配置模型中识别，无独立音频页面。
- 无头 Qt 测试与云端安全测试不能替代目标平台原生 GUI / 打包产物验收；真实素材回归只在本地执行。
- `build/make_license.py` 引用的应用侧校验模块当前不存在，激活码工具未接入运行时。
- 网络盘 / 云同步目录使用 SQLite 存在锁冲突与同步风险：当前实现会自动禁用 WAL 并回退 DELETE 日志模式，但仍建议数据库放在本机磁盘。

---

## 文档

- [用户手册](DITWorkstation/docs/用户手册.md) —— 应用内「帮助 → 用户手册...」渲染的同一份文档
- [变更记录](DITWorkstation/docs/CHANGELOG.md)
- [专业版与普通版功能模式调整方案](DITWorkstation/docs/功能模式开关设计方案.md)
- [TB 级素材导入与备份吞吐优化方案](DITWorkstation/docs/TB级素材导入与备份吞吐优化方案.md)
