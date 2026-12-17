# DIT 工作站

> 面向影视 / 摄影数据管理的原生桌面应用 —— 从素材导入、安全备份、RAW 整理到报告生成的一站式 DIT 工作流

DIT 工作站基于 PySide6 构建原生桌面界面，用 SQLite 做本地持久化，覆盖媒体导入、多目标校验备份、ASC MHL v2 交接、RAW 提取、RAW 转 JPG、批量重命名、场记、素材库与 PDF / CSV 报告。全部数据留在本机，不依赖服务端。

**版本**：默认 `alpha.YYYYMMDD`（模块导入当天本地日期）；构建时可用环境变量 `DIT_BUILD_VERSION` 覆盖。版本号显示在窗口标题与「帮助 → 关于 DIT 工作站」，**不在状态栏**。

---

## 目录

- [功能范围](#功能范围)
- [三种使用场景](#三种使用场景)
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

左侧导航按 SOP 顺序分为两组、共 **7 项**（团队 / 个人模式），导航可折叠（宽度 220px / 64px，窗口宽 <1100px 自动折叠，手动折叠状态持久化到 QSettings）：

| 分组 | 导航项 | 核心能力 |
|------|--------|----------|
| 工作台 | 项目概览 | 4 张统计卡（已导入素材 / 已备份素材 / 拍摄日志数 / 素材总大小）、SOP「下一步」提示与 4 个快捷入口（① 媒体导入 ② 数据备份 ③ 拍摄日志 ④ 生成报告）、项目归档 / 恢复、项目模板、最近 5 条审计记录 |
| 工作流 | 媒体导入 | 扫描存储卡、按类型 / 时间筛选、勾选导入、缩略图预览、引用或复制模式、校验和、关联拍摄日志 |
| 工作流 | 数据备份 | 多目标并行拷贝、XXHash64 / MD5 校验、断点续传与失败重试、增量备份、备份前空间预检、数据安全概览、ASC MHL v2 导出 / 导入校验、从备份回拷 |
| 工作流 | RAW 提取 | 按 JPG 文件名（stem，大小写 / Unicode 归一化）匹配 RAW，提取后可自动入库并继承 `log_id` |
| 工作流 | 照片微调 | RAW 转 JPG：逐张自动调色 + 9 项 Camera Raw 微调 + 自定义白平衡 + 质量 1–100；优先 ps-skill / Photoshop Camera Raw，失败回退 rawpy |
| 工作流 | 文件重命名 | 模板变量批量重命名、预览确认、防覆盖、同步数据库路径、回退上次重命名 |
| 工作流 | 素材库 | 「素材」标签页：多维筛选、分页列表、EXIF / 视频详情、评级、标签备注、XMP sidecar、丢失检测与重新链接、批量整理、CSV 导出、跨项目查重、保存搜索、拍摄时间线；「场记」标签页（团队模式）：场景 / 镜头 / 镜次管理与素材关联、CSV 导入导出 |

**不在一级导航的入口**（工作台动作 / 菜单 / 对话框）：

- **报告生成**：从「项目概览 → ④ 生成报告」或命令面板打开 `ReportDialog`，支持「数据备份报告」「素材统计报告」两种 PDF；操作审计 PDF 在「设置 → 日志查看器…」导出。
- **设置**：「设置」菜单（`Ctrl+,`）含设置对话框、回收站、日志查看器、任务中心（团队）、KIOSK 跟机模式（团队）。
- **帮助**：应用内用户手册（渲染 `docs/用户手册.md`）、重新启动新手向导（`Ctrl+Shift+H`）、SOP 操作链说明（团队）、快捷键大全、关于。
- **全局命令面板**（`Ctrl+K`）：导航跳转、工作区 / 项目搜索、路径 / URL 直接运行；快速命令为「场记…」「生成报告…」「打开文件管理器…」「打开日志目录…」「打开设置…」。命令面板的导航清单只有 6 项（项目概览 / 媒体导入 / 数据备份 / RAW 提取 / 文件重命名 / 素材库），**不含照片微调**；照片微调请走左侧导航或 `Ctrl+5`。
- **存储卡自动化**：插卡检测、EXIF 相机品牌机型识别、擦除保护状态、多卡串行队列、可配置 SOP 链（import / backup / raw_extract / rename / report）、post-ingest 钩子、KIOSK 跟机模式。

### RAW 转 JPG 约定

- 一次添加多张 RAW，在列表中单选照片单独调整；导出时逐张计算自动色调，手动修改只覆盖当前照片的字段，可用「恢复当前照片的自动设置」清除手动值。参数仅保存在当前页面会话。
- 程序在临时目录处理原片与已有 XMP 的副本；Photoshop 输出 TIFF 后按指定质量编码为 JPG，默认质量 90（范围 1–100），输出沿用原文件名并改为 `.jpg`。
- 同名 JPG 可选择覆盖、跳过或取消；批次内重名会要求移除冲突项后分批导出。
- **macOS**：通过 AppleScript 调用 Photoshop 桌面版，需在「系统设置 → 隐私与安全性 → 自动化」授权；可用 `PHOTOSHOP_APP` 指定应用路径。
- **Windows**：通过 PowerShell 调用 `Photoshop.Application` COM 对象；建议先启动一次 Photoshop。多版本共存时由系统 COM 注册决定版本。
- 内置 ps-skill，使用内置版本无需另装 Python；通过 `PS_SKILL_DIR` 或 `app_config.ps_skill_dir` 指定外部脚本时需 Python 3.10+，可用 `PS_SKILL_PYTHON` 指定解释器。
- Photoshop 不可用 / 权限不足 / 脚本超时 / 渲染失败时回退 rawpy 自动亮度；回退数量在结果中显示，悬停文件可看原因。照片微调的 RAW 支持范围大于导入模块（ps-skill 25 种扩展名 ∪ 应用 10 种）。

---

## 三种使用场景

在「设置 → 常规 → 使用场景」切换，**重启后生效**；只裁剪界面与交互，不删除数据库数据，可随时切回：

| 模式 | 导航 | 说明 |
|------|------|------|
| 团队模式（默认） | 7 项 | 完整工作流：工作区、场记、评级、报告、模板、归档、审计、存储卡自动化、KIOSK、任务中心、多目标备份、MHL 导出 |
| 个人模式 | 7 项（与团队相同导航） | 隐藏工作区操作、场记标签、评级、报告、项目模板、归档 / 恢复、审计面板、SOP 团队引导、相机卡自动化、KIOSK、任务中心、备份方案模板、MHL 导出；备份仅允许单目标。项目归入 `default` 工作区 |
| 极简模式 | 仅「媒体导入」 | 其余视图不实例化、菜单与快捷键同步隐藏；「复制到保存目录」默认勾选，目标为 `<保存目录>/<项目名>/`；设置与导入页均可指定保存目录，未设置时导入即时提示选择；相机卡监控仍保留用于跳转导入 |

非法 / 缺失 `usage_mode` 一律回退团队模式。模式写入 `settings.json` 的 `app_config.usage_mode`，保存目录写入 `app_config.minimal_import_target_dir`。

---

## 技术栈与依赖

| 技术 | 版本 / 说明 |
|------|-------------|
| Python | 3.11+（CI 固定 3.11；本地验证环境 3.13.9） |
| PySide6 | 6.11.1（含 Addons / Essentials / shiboken6） |
| SQLite | 标准库内置，WAL 模式、线程级连接池、外键约束、FTS5（不可用时回退 LIKE） |
| xxhash | 3.8.1（XXHash64 校验） |
| Pillow | 12.3.0（图像处理 / 缩略图） |
| ExifRead | 3.5.1（EXIF 读取） |
| pymediainfo | 6.1.0（视频元数据，需系统 MediaInfo 动态库） |
| reportlab | 5.0.0（PDF 报告，缺中文字体时回退 STSong-Light CID 字体） |
| rawpy | ≥0.21.0（RAW 解码与缩略图，正式构建必需） |
| av (PyAV) | ≥14.0.0（视频抽帧，正式构建必需） |
| PyInstaller | 6.21.0（原生打包） |
| pytest | 9.1.1；ruff 0.16.3 |

**系统级依赖**：

- MediaInfo：正式 macOS / Windows 构建必须在构建机上可找到动态库（`brew install mediainfo`；Windows 安装后设置 `MEDIAINFO_DLL`），spec 会随包分发；缺失时打包脚本直接失败。
- ffmpeg：可选，用于视频缩略图抽第 1 秒帧；未安装则依次尝试 macOS QuickLook（`qlmanage`）与 PyAV，全失败显示占位图。
- Photoshop（可选）：照片微调优先走 Photoshop Camera Raw，缺失时回退 rawpy。
- PDF 中文字体：优先系统字体（macOS PingFang 等 / Windows 微软雅黑 / Linux 文泉驿 / Noto），均未命中时用 ReportLab 内置 CID 字体。

`build/make_license.py` 是**卖家侧离线激活码签发工具**（依赖 `cryptography`，不写入 `requirements.txt`），当前应用代码未包含对应校验模块，不参与运行时。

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
│   └── make_license.py          卖家侧激活码签发工具
└── DITWorkstation/
    ├── DITWorkstation/          应用主包
    │   ├── main.py              入口
    │   ├── App/                 配置 / 版本 / 会话 / 导航 / 功能模式
    │   ├── Models/              dataclass 与枚举
    │   ├── Services/            业务逻辑 + repositories 仓储层
    │   ├── Utils/               工具 / 扫描器 / 后台线程（惰性导出）
    │   ├── ViewModels/          TaskViewModel 任务状态机
    │   ├── Views/               Qt 视图与 Widgets、Styles
    │   └── Plugins/             内建插件注册表 + ps_skill 资源包
    ├── DITWorkstationTests/     测试（local/ 为本地专属）
    ├── docs/用户手册.md / CHANGELOG.md
    └── pytest.ini
```

---

## 安装与运行

```bash
cd /path/to/DIT_tools
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python DITWorkstation/main.py      # 入口：DITWorkstation/DITWorkstation/main.py
```

- 首次启动且数据库中无项目时自动弹出首启向导：团队 5 页（欢迎 → 创建工作区 → 创建项目 → SOP 提示 → 完成），个人 / 极简 3 页（欢迎 → 创建项目 → 完成；极简使用精简文案）。完成后自动选中创建的工作区 / 项目并跳转到「媒体导入」。
- 开发态数据库位于仓库根 `data/dit_workstation.db`。
- macOS 源码运行照片微调需要自动化授权；Windows 需要 Photoshop 已启动过一次。

---

## 配置与参数

所有持久化设置写入 `settings.json` 的 `app_config` 段（固定目录，与数据库目录解耦），由「设置」对话框管理：

| 分组 | 配置项 | 默认值 / 说明 |
|------|--------|---------------|
| 常规 → 使用场景 | `usage_mode` | `team`；可切 `personal` / `minimal`，重启生效 |
| 常规 → 使用场景 | `minimal_import_target_dir` | 极简模式保存目录，空则导入时提示 |
| 常规 → 数据存储位置 | `db_dir` / `report_dir` / `log_dir` / `thumbnail_cache_dir` | 可分别「更改…」「打开」；数据库目录更改会移动 `.db`/`-wal`/`-shm` 并提示重启，其余立即生效 |
| 常规 → 清理临时文件 | — | 删除日志（含轮转）/ 清理缩略图缓存，删除前显示数量与占用 |
| 常规 → 最近路径 | — | 统计并清空「选择目录」的最近记录 |
| 备份与校验 → 备份默认 | `verify_after_copy` | `True`，备份页复选框的默认值 |
| 备份与校验 → 备份默认 | `verify_source_reread` | `False`，开启后所有目标验证通过时重读源卡比对哈希（源读取时间翻倍） |
| 备份与校验 → 完整性校验 | `integrity_check_interval_hours` / `integrity_check_scope` | 0（禁用）；范围 `all` / `backup`，间隔 1–2160 小时 |
| 自动化 → 存储卡 | `auto_detect_volume` / `skip_processed_cards` | `True` / `True`；插卡跳转导入、按内容指纹去重 |
| 自动化 → 存储卡 | `auto_card_automation_enabled` / `auto_card_import` / `auto_card_backup` | `False` / `True` / `False`；插卡自动执行配置 |
| 自动化 → 存储卡 | `auto_card_steps` / `auto_card_project_id` / `auto_card_template_id` | SOP 步骤列表（import / backup / raw_extract / rename / report）、关联项目、备份方案 |
| 自动化 → 存储卡 | `auto_card_raw_output_dir` / `auto_card_rename_pattern` / `auto_card_report_path` | RAW 提取输出目录、重命名模板、报告 PDF 路径 |
| 自动化 → 存储卡 | `post_ingest_hook_command` | 完成后执行的 shell 命令，留空禁用；提供平台预设 |
| 高级 | — | 导出 / 导入 `settings.json`（导入按同名键合并，重启生效） |

**程序内常量**（`AppConfig`，非全部在界面暴露）：`checksum_buffer_size` 4MB、`checksum_cache_size` 10000、`checksum_persistent_cache_size` 100000、`search_page_size` 500、`max_import_workers` 4、`saved_search_limit` 20、`operation_log_retention_days` 180、`task_history_limit_per_project` 200。注意 `max_parallel_copies`（默认 4）定义了但当前代码未使用——备份并行数实际等于本次备份的目标数量。

**环境变量**：

| 变量 | 用途 |
|------|------|
| `DIT_BUILD_VERSION` | 覆盖应用版本号 |
| `DIT_PERSONAL_WS_PATH` | 个人模式默认工作区物理路径 |
| `PHOTOSHOP_APP` / `PHOTOSHOP_EXE` | 指定 Photoshop 路径 |
| `PS_SKILL_DIR` / `PS_SKILL_PYTHON` | 外部 ps-skill 目录与 Python 解释器 |
| `MEDIAINFO_DLL` | Windows 构建时指定 MediaInfo.dll |
| `DIT_EXIF_FIXTURE_ROOT` / `DIT_EXIF_WORK_ROOT` / `DIT_RAW_ROOT` / `DIT_RAW_WORK_ROOT` | 本地真实素材测试目录 |
| `DIT_EXIF_FULL_SCAN` / `DIT_RAW_FULL_SCAN` | 显式开启全量真实素材扫描 |

---

## 主要操作流程

1. **初始化**：首启向导创建工作区（团队）与项目 → 进入媒体导入。
2. **导入**：选源目录 → 勾选类型 / 递归 → 扫描 → 按时间筛选（可选）→ 勾选文件 → 选择「计算校验和」「复制到工作区」「关联拍摄日志」→ 开始导入。复制模式下若目标已有同名文件会先弹确认；重复路径按项目查重跳过。
3. **备份**：选源路径 → 添加目标（团队可多目标、个人单目标）→ 选算法与验证选项 → （可选）增量备份 / 保存方案 → 开始备份。先做空间预检与同名文件确认，再并行拷贝、边拷边算哈希、可选复读源卡；完成后关联项目时自动登记素材并回写备份位置。
4. **交接**：备份后「导出 MHL 校验清单」生成 ASC MHL v2 XML（`<ascmhl version="2.0">`）；收到外部清单时用「导入 MHL 校验」逐文件核对。
5. **整理**：RAW 提取（匹配 stem）→ 照片微调（RAW 转 JPG）→ 文件重命名（预览 / 执行 / 回退）。
6. **场记**：素材库 → 场记标签页填写 scene / shot / take 等，关联素材或从代表素材填充 EXIF；支持 CSV 导入导出（业务键：场景+镜头+镜次）。
7. **复核与交付**：素材库筛选 / 详情 / 评级 / 标签 / 时间线；必要时重新链接丢失素材或导出 CSV；项目概览点击「生成报告」输出 PDF。

**恢复类操作**：删除素材 / 项目进回收站保留 30 天（「设置 → 回收站…」恢复，不删磁盘文件）；备份中断可在备份历史「重试失败文件」；项目归档 zip 可恢复到当前工作区（含安全检查）。

---

## 输入输出与数据存储

**主要输入**：存储卡 / 本地目录中的图片、视频、RAW、音频；外部 MHL 清单；拍摄日志 CSV；项目归档 zip；`settings.json`。

**主要输出**：SQLite 数据库、素材 JPG、ASC MHL XML、PDF / CSV 报告、素材清单 CSV、项目归档 zip、缩略图 PNG 缓存、日志。CSV 统一 `utf-8-sig`（Excel 可直接打开）。

**数据目录**：

| 用途 | 开发态 | 打包后 macOS | 打包后 Windows | 打包后 Linux |
|------|--------|--------------|----------------|--------------|
| 数据库 / 设置 | `data/` | `~/Library/Application Support/DITWorkstation/` | `%APPDATA%\DITWorkstation\` | `~/.local/share/DITWorkstation/` |
| 报告 | `~/Documents/DIT_Reports/`（Windows 取系统「文档」已知文件夹） | 同左 | 同左 | 同左 |
| 日志 | `~/.dit_workstation/logs/` | 同左 | 同左 | 同左 |
| 缩略图 | `data/thumbnails/` | 数据库目录下 `thumbnails/` | 同左 | 同左 |

默认目录不可写时依次回退到 `~/.ditworkstation/`、系统临时目录；日志目录初始化失败时仍可运行并只输出控制台日志。日志使用 `RotatingFileHandler`（单文件 5MB，保留 10 个）。

**数据库**：SQLite WAL + 外键 + busy_timeout 5s，线程级连接池；版本化迁移 `user_version`（当前 v11，v1–v11 幂等），升级前自动生成 `*.pre-migration.bak`；**16 张业务表 + 24 个显式索引 + 1 张 FTS5 虚拟表**（`media_assets_fts`，不可用时回退 LIKE）：`workspaces`、`projects`、`shots`、`shooting_logs`、`media_assets`、`asset_tags`、`backup_jobs`、`task_history`、`operation_logs`、`recycle_bin`、`rename_history`、`project_templates`、`backup_templates`、`checksum_cache`、`storage_health_snapshots`、`saved_searches`。

---

## 异常处理与数据安全

- **槽函数异常安全**：`safe_slot` 装饰器按异常类型给出友好提示，并提供「复制错误信息」按钮。
- **后台任务**：`TaskViewModel` + `WorkerThread` 统一状态机（idle / running / cancelling / cancelled / completed / failed / recoverable），支持进度、取消与任务历史持久化；关闭窗口时先确认等待，避免强杀线程导致写半截。
- **备份**：空间预检、边拷边算校验和、拷贝后验证、失败文件记录与断点续传、残缺目标文件清理；源卡复读发现内容变化时把卡标记为 failed 并警告勿擦除。
- **擦除保护**：按内容指纹（关键目录 + 顶层媒体文件名采样，SHA-256 前 24 位）维护 `verified` / `pending` / `failed` 状态，最多保留 50 张卡；仅 `verified` 显示「可安全格式化」。
- **归档恢复**：校验 zip 成员路径（拒绝绝对 / 父目录跳转 / NUL）、单文件 50GiB 与总量 200GiB 上限、符号链接越界检查；先写临时目录、校验通过后再移入目标，失败不留半成品。
- **删除保护**：素材 / 项目软删除进回收站 30 天；「清理丢失素材」只删数据库记录；重命名回退仅在文件状态可确认时执行。
- **校验和缓存**：进程内 LRU（10000 条）+ SQLite 持久化（100000 条），按路径 + 大小 + 纳秒修改时间 + 算法校验；完整性验证强制绕过缓存读真实内容。
- **路径安全**：跨平台文件名净化（Windows 非法字符 / 保留名 / UTF-8 字节截断）、`..` 逃逸防护、归档与回拷相对路径校验。

---

## 架构说明

分层：`App（配置 / 会话 / 导航 / 模式）→ Models（dataclass + Enum）→ Services（业务 + repositories）→ ViewModels（任务状态）→ Views（Qt UI）→ Utils（工具 / 扫描 / 线程）`。

- 共享单例：`get_db_service()` / `get_checksum_service()` / `get_metadata_service()` / `get_thumbnail_service()` / `get_report_service()` / `get_asset_relink_service()`，双重检查锁。
- `EventBus` 广播 `assets_changed` / `logs_changed` / `projects_changed` / `workspaces_changed` / `all`，视图按需刷新。
- `NAV_ITEMS` / `NAV_GROUPS` 是导航单一事实源；`get_nav_index()` 按激活列表返回索引（未激活返回 `None`）；视图按需实例化，未激活视图不创建。
- 数据库门面 `DatabaseService` 下接 11 个仓储类（工作区 / 项目 / 模板 / 日志 / 素材 / 回收站 / 重命名 / 备份作业 / 任务 / 校验和缓存 / 保存搜索）。
- 内建插件注册表 `Plugins/registry.py` 登记 `adobe.ps_skill`（id `adobe.ps_skill`，版本 1.0.0），应用通过 `Services/ps_skill_bridge.py` 调用；注册表只管理元数据，不自动加载任意第三方代码。
- 主题：`Views/Styles/theme.py` 定义浅色 / 深色两套调色板与 QSS 构建函数；当前应用启动只用默认浅色，`apply_global_style()` 未暴露切换入口。

---

## 测试

测试按环境分为两类，`pytest.ini` 注册 `ci` / `local_only` / `requires_local_media` / `full_library_scan` 四个 marker 并启用 `--strict-markers`：

| 分类 | 位置 | 实际用例数 | 云端流水线 |
|------|------|-----------|------------|
| 云端安全 | `DITWorkstationTests/test_*.py` | 553（合成数据 / mock / 临时目录 / offscreen Qt） | 执行 |
| 本地专属 | `DITWorkstationTests/local/` | 22（真实 JPG/RAW 回归与全量扫描） | 不收集、不触发 |

三重排除：`conftest.py` 在检测到 `CI` / `GITHUB_ACTIONS` 时从收集阶段忽略 `local/`（`collect_ignore` + `pytest_ignore_collect` + `pytest_collection_modifyitems`）；CI workflow 与打包脚本再显式传入 `--ignore=DITWorkstationTests/local -m "not local_only"`。

```bash
cd DITWorkstation
# 云端安全测试（本机 macOS / Python 3.13.9 实测：552 passed, 1 skipped，覆盖率 65%）
QT_QPA_PLATFORM=offscreen pytest DITWorkstationTests/ --ignore=DITWorkstationTests/local -m "not local_only" -v
# 全量（云端安全 + 本地专属，共 575）
pytest DITWorkstationTests/ -v
# 本地真实素材回归（缺素材时自动跳过；全量扫描需显式开启）
pytest DITWorkstationTests/local -q
DIT_EXIF_FULL_SCAN=1 DIT_RAW_FULL_SCAN=1 pytest DITWorkstationTests/local -q
```

CI 门禁：Ubuntu 无头 Qt 跑 pytest（`--cov-fail-under=50`）+ Ruff lint / format + Pyright；随后在 macOS / Windows 原生 runner 上分别 PyInstaller 打包与冒烟启动。无头测试不能替代原生 GUI、文件系统与外接存储卡验收。

**独立性能基准**（生成独立数据库，不改应用数据）：

```bash
python build/benchmark_database_workloads.py --assets 10000
python build/benchmark_database_workloads.py --assets 10000,50000,100000 --output-dir /tmp/dit-benchmarks
```

---

## 打包与发布

```bash
# macOS（需在 macOS 主机）
brew install mediainfo
bash build/build_macos.sh
# 产物：dist/DITWorkstation.app（onedir，依赖在 Contents/Frameworks）+ dist/DITWorkstation.dmg（hdiutil 可用时）

# Windows（需在 Windows 主机，安装 MediaInfo 或设置 MEDIAINFO_DLL）
build\build_windows.bat
# 产物：dist\DITWorkstation.exe（单文件，含 longPathAware 清单）
```

脚本流程：环境 / 版本预检（Python 3.11+、MediaInfo）→ 创建 / 复用 venv → 安装依赖 → 跑云端安全测试门禁 → PyInstaller 打包 →（macOS）生成 DMG。macOS 用 adhoc 签名 + entitlements（Hardened Runtime）；正式分发需 Developer ID 签名与公证（CI 中通过可选 Secrets 完成）。

PyInstaller 不支持交叉编译，需各平台原生构建；Linux 可源码运行，但 spec 有单文件分支、没有专用打包脚本，也未纳入 CI 打包验证。CI 在推送 `main` 时发布滚动 `nightly` 预发布，推送 `v*` 标签时发布正式 Release，只上传 `.dmg` 与 `.exe`（`.app` 是目录，作为 DMG 内容分发）。

---

## 限制与已知约束

- 版本号不在状态栏显示，仅在窗口标题与「关于」对话框。
- 「深浅主题切换」「启动时自动更新检查」在代码中没有用户入口 / 实现：主题有双调色板基础设施但未暴露切换，自动更新相关逻辑不存在。
- `AppConfig.max_parallel_copies` 未被使用；备份并行度等于本次目标数。
- 命令面板没有「照片微调」入口，需走左侧导航。
- MHL 服务层提供按 `<目标>/.ascmhl/<名称>-<代数>-ascmhl.xml` 目录约定写入的函数，但界面的「导出 MHL 校验清单」是让用户选择保存路径导出单个 XML，不自动写入 `.ascmhl` 目录 / 递增代数。
- 个人模式「备份」隐藏 MHL 导出与方案模板，仅单目标；极简模式只保留媒体导入，无备份 / 检索 / 报告。
- 视频元数据依赖 MediaInfo；缩略图依赖 ffmpeg / QuickLook / PyAV；照片微调依赖 Photoshop，缺失时功能降级。
- 报告字体依赖系统中文字体（缺失时回退 ReportLab CID 字体 STSong-Light，不嵌入字体）。
- 无头 Qt 测试与本地实测不能替代目标平台原生 GUI / 打包产物验收；真实素材回归与全量扫描只在本地执行。
- 音频格式在 `AppConfig.audio_extensions` 中定义并可被扫描器识别，但没有独立的音频管理页面。
- `build/make_license.py` 引用的应用侧校验模块当前不存在，激活码工具未接入运行时。

---

## 文档

- [专业版与普通版模式调整方案](DITWorkstation/docs/功能模式开关设计方案.md) —— 版本功能划分、窗口组织、首页布局与热切换状态
- [用户手册](DITWorkstation/docs/用户手册.md) —— 应用内「帮助 → 用户手册…」渲染的同一份文档
- [变更记录](DITWorkstation/docs/CHANGELOG.md)
