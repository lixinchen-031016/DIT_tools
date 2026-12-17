# DIT 工作站 TB 级素材导入 / 校验 / 备份 —— 百倍吞吐优化方案

> 分析对象：`https://github.com/lixinchen-031016/DIT_tools`（克隆于 `/workspace/DIT_tools`，主分支）
> 代码规模：约 4.8 万行 Python，PySide6 桌面应用，SQLite 本地持久化
> 目标场景：单次作业 1–100 TB、10 万–400 万文件、1–4 个备份目标、全量校验
> 本文性质：现状分析 + 目标架构 + 可落地改造清单 + 验收方法，不含代码改动

---

## 0. 执行摘要

### 0.1 一句话结论

这套程序的正确性设计（校验和缓存、断点续传、多目标、MHL、失败隔离）已经比较完整，但**它是"单流正确性优先"的实现，不是"吞吐优先"的实现**。在 TB / 十万文件量级，限制吞吐的主要不是磁盘带宽，而是四类**时间放大**：

1. **O(N²) 快照持久化**：每完成 1 个文件就把整个文件清单 JSON 序列化并整行重写一次；
2. **单流数据面**：备份并行度等于目标数，单个目标内部严格串行；每个目标各自重读源；
3. **逐文件数据库事务**：校验缓存"读一次写一次、写一次再写一次"，每个文件至少 2 个 SQLite 写事务；
4. **UI / 进度洪泛**：每个 4 MB 数据块、每个文件都跨线程发信号并在日志框追加一行。

把上述放大消除并把设备队列填满后，**在"多文件 + 多目标 + 全量校验"的真实 DIT 负载上，端到端时间下降 100 倍是可实现的**；但对"少量超大文件 + 单目标"的负载，物理带宽会先成为上限，此时应把目标定义为"吃满设备 85% 以上带宽"，而不是机械追求 100 倍。

### 0.2 百倍是否可达（条件式结论）

| 负载类型 | 现状主要瓶颈 | 优化后 | 端到端提速 | 100× 前提 |
|---|---|---|---|---|
| 40 万文件 / 4 TB（照片卡，2 目标） | O(N²) 快照 + 逐文件事务 | 数据面饱和 | **50–120×** | 同机 NVMe 即可 |
| 3 万文件 / 4 TB（视频卡，2 目标） | 单流拷贝 + 校验复读 + 逐文件快照 | 数据面饱和 | **8–20×** | 需 4–8 条 NVMe 并行或 100GbE |
| 200 万文件 / 4 TB（小文件，1 目标） | 扫描 stat + 每文件开销 + UI | 流水线化 | **20–60×** | 元数据面必须重构 |
| 1 个 4 TB 大文件 / 1 目标 | 单盘写带宽 | 单盘写带宽 | **≈1×** | 物理上限，除非多盘条带 |

**结论**：百倍来自"**把被放大掉的时间拿回来** + **把设备队列填满** + **必要时增加并行设备**"，三者缺一不可。方案按此拆成 P0–P5 六个阶段，P0/P1 不改变任何校验语义，风险最低、收益最大。

### 0.3 预期收益分解（乘数账本）

| 杠杆 | 现状证据 | 目标 | 吞吐乘数（条件） |
|---|---|---|---|
| 消除 O(N²) 快照 | 实测 2000 文件 5.88 s；外推 10 万文件 4.1 h、40 万文件 65.3 h | 追加式 journal，秒级 | **10–100×**（文件数越多越大） |
| 单流 → 设备级并行 | 每目标 1 个线程（`max_workers=target_count`） | 每设备 8–32 个在飞请求 | **4–12×**（NVMe）/ 1–2×（HDD） |
| 单读多写扇出 | 每个目标各读一遍源 | 源只读 1 次，写入 N 目标 | **1.5–3×**（双目标），N×（多目标） |
| 导入"哈希 + 拷贝"合并 | 复制模式读源 2 次 | 读源 1 次 | **≈1.8×** |
| 逐文件事务 → 批量组提交 | 每文件 2 次写事务 | 每 500–2000 条 1 次 | **1.5–5×** |
| UI 洪泛 → 10 Hz 聚合 | 每 4 MB 一次信号、每文件一行日志 | 10 Hz | **1.2–2×**（大文件数） |
| 分块多核哈希 | 单文件单线程 | 单文件 N 线程 | **2–8×**（大文件 CPU 面） |
| 校验分级 | 拷贝后整文件复读 | L1 边拷边校验 + 延迟冷读 | **1.5–2×** |
| 扫描一次 stat | 每文件 2–3 次 stat | 1 次 | **1.1–1.5×**（百万文件） |
| 硬件并行 | 单 NVMe | NVMe RAID / 100GbE | **2–10×** |

> 乘数不可无条件连乘：当数据面已经打满设备带宽时，后续 CPU/DB 优化不再增加端到端吞吐。方案的目标是让**每一层都不是短板**，并用基准测试证明短板位置。

---

## 1. 判定口径与基线（先定义"百倍"）

### 1.1 指标

| 指标 | 定义 | 用途 |
|---|---|---|
| 端到端吞吐 `TP` | 素材总字节 / 墙钟时间（GB/s） | 唯一的"百倍"判定指标 |
| 带宽利用率 `U` | `TP / min(源设备带宽, Σ目标设备带宽)` | 判断是否还有工程空间 |
| 文件处理速率 | files/s（元数据、DB、扫描） | 小文件场景的主指标 |
| 校验开销比 | 校验额外耗时 / 纯拷贝耗时 | 速度与准确性的平衡点 |
| 校验置信度 | `1 − 未检出错误概率` | 准确性指标 |
| UI 事件循环滞后 | 主线程事件循环 p99 延迟 | 防止"后台很快、界面卡死" |
| 崩溃恢复损失 | kill -9 后重跑的工作量 | 断点续传质量 |

### 1.2 "百倍"的严格定义

```
提速倍数 = T_baseline / T_optimized
T = max( 数据面时间, CPU 面时间 ) + 串行开销（扫描/DB/UI/序列化）
```

- **数据面时间** = 读写字节数 / 设备聚合带宽。这是物理下限，只能靠减少读写遍数或增加设备并行来降低。
- **串行开销** = 扫描、快照序列化、逐文件事务、UI 阻塞。当前在十万文件量级，这一项远大于数据面时间，是百倍空间的主要来源。
- 因此**必须先测基线**（第 10 章给出基准矩阵），否则无法区分"工程问题"和"物理问题"。

### 1.3 本机实测（用于校准，不代表生产硬件）

在分析环境（2 vCPU、虚拟盘）上得到的事实：

| 项目 | 结果 | 说明 |
|---|---|---|
| O(N²) 快照：2000 文件逐文件保存全量 JSON | **5.88 s**，写放大 0.7 GB | 与 `backup_job_repository.save()` 的行为一致 |
| 同数据量改为追加式 journal（500 条/批） | **0.009 s** | **642×** |
| 外推 10 万 / 40 万文件 | **4.1 h / 65.3 h** | 仅序列化 + DB，不含任何文件拷贝 |
| 校验缓存逐文件提交 vs 500 条/批 | 0.17 s vs 0.007 s | **23×** |
| 页缓存内哈希单核 | md5 523 MB/s、sha256 212 MB/s、blake2b 657 MB/s | 该机器无 SHA-NI；生产机通常更高 |
| 页缓存内读取 512 MB | 5.6 GB/s | 纯读基线 |
| 4 MB 块拷贝 512 MB | 150 MB/s | 虚拟盘写带宽限制，非代码问题 |

> 结论：**在几十万文件规模，数据库/序列化层面的放大已经可以把一次 4 TB 作业拖到数十小时**，与磁盘快慢无关。这是本方案的第一优先级。

---

## 2. 代码库地图与三条关键链路

### 2.1 关键模块

| 层 | 文件 | 职责 |
|---|---|---|
| 入口/配置 | `DITWorkstation/App/__init__.py` | 全局配置：`checksum_buffer_size=4MB`、`checksum_cache_size=10000`、`max_import_workers=4`、`verify_after_copy=True`、`max_parallel_copies`（**未被使用**） |
| 校验 | `Services/checksum_service.py` | xxh64/md5、内存 LRU、SQLite 持久缓存、边拷边算、批量校验 |
| 导入 | `Services/media_import_service.py` | 扫描、4 线程哈希/EXIF/复制、末尾一次性批量入库 |
| 备份 | `Services/backup_service.py` | 按目标并行、逐文件串行拷贝、拷贝后复读校验、源卡复读、MHL |
| 校验执行 | `Services/mhl_service.py` | 逐条串行核对 MHL；仅支持 `xxh64`/`md5` |
| 数据库 | `Services/database_service.py` | WAL、线程级连接、20 MB cache、FTS5 |
| 备份作业持久化 | `Services/repositories/backup_job_repository.py` | **每次保存都整行重写完整快照 JSON** |
| 校验缓存 | `Services/repositories/checksum_cache_repository.py` | 命中即 `UPDATE accessed_at`；每次写入独立事务 |
| 素材批量入库 | `Services/repositories/asset_repository.py` | `executemany` + 每行 FTS + 每行 shot 查询 |
| 扫描 | `Utils/scanner.py` | `os.scandir` 递归、每文件额外 `is_file()` |
| 后台线程 | `Utils/workers.py` | QThread 封装、进度/完成信号 |
| UI | `Views/backup_view.py`、`Views/media_import_view.py` | 进度条、逐文件日志 |

### 2.2 导入链路（现状）

```
扫描目录（单线程 os.scandir，返回全部 Path 并排序）
  → ThreadPool(4)
      每个文件：
        stat → 计算校验和（完整读 1 次）
             → 读 EXIF/视频元数据（再读文件头/依赖 MediaInfo）
             → [复制模式] shutil.copy2（再读 1 次 + 写 1 次）
  → 全部完成后一次性 add_media_assets_batch()
      → 每行 ensure_shot_id（一次查询）
      → 每行 FTS 删除+插入（两条语句）
  → 写审计日志
```

问题：并行度被硬编码为 4；复制模式下源文件读 2 次；哈希与拷贝不重叠；全部结果先驻留内存再入库，崩溃即全丢；EXIF/MediaInfo 与哈希抢同一批线程；每文件 2 次校验缓存写事务。

### 2.3 备份链路（现状）

```
scan_source（再 stat 一次）
  → ThreadPool(max_workers=目标数)
      每个目标线程内，逐文件串行：
        [目标已存在且大小一致] → 读源哈希 + 复读目标哈希 → 跳过
        [否则] copy_file_with_checksum（读源 + 写目标，同时哈希）
               → verify_file（完整复读目标）
               → 每完成 1 个文件：persist_callback()
                    → save_backup_job()：json.dumps(整个文件清单) + INSERT OR REPLACE
  → 全部目标完成后：可选复读源卡
  → finalize：再保存一次、回写 backup_locations、审计
```

问题：单目标内部零并行；每个目标各读源一次；拷贝后立即复读目标（很可能是页缓存，既慢又不证明持久化）；每文件全量快照（O(N²)）；逐文件日志（UI 无界增长）。

### 2.4 独立校验链路（现状）

- `verify_backup()`：遍历项目素材，**单线程**逐个复读目标并比对哈希；
- `verify_against_mhl()`：**单线程**逐条核对，且每条都 `resolve()` 根目录与文件路径；
- `integrity_scheduler`：定时在 UI 线程外触发上述校验，但校验本身仍是单流。

---

## 3. 瓶颈定位（按 TB 级影响排序）

> 证据均取自当前代码；影响为在 10 万–40 万文件、TB 级数据下的量级判断。

| 编号 | 瓶颈 | 代码证据 | 机制 | TB 级影响 | 严重度 |
|---|---|---|---|---|---|
| **B1** | 备份快照 O(N²) | `backup_service.py:935-936, 973-977`；`backup_job_repository.py:14-54` | 每完成 1 个文件就把整个 `_files_cache`（含每个文件的 checksum）`json.dumps` 后整行 `INSERT OR REPLACE` | 40 万文件 ≈ 65 h 纯 DB/序列化；且每次持锁，目标线程互相排队 | **致命** |
| **B2** | 单目标单流 | `backup_service.py:438-456, 809-970` | 并行度 = 目标数；目标内文件串行；每文件读→哈希→写→复读 | 单 NVMe 只能用到 1 个队列深度，约 1/4–1/8 带宽 | **致命** |
| **B3** | 每文件 2 次写事务 | `checksum_cache_repository.py:24-44, 65-81` | 缓存命中也 `UPDATE accessed_at`；写入独立事务 | 40 万文件 ≈ 80 万次提交，WAL 反复增长 | **高** |
| **B4** | 拷贝后整文件复读 | `backup_service.py:915-929` | 写完立刻 `verify_file` 全文复读；很可能命中页缓存，不证明落盘 | 4 TB × 目标数 的额外读；时间 +50–100% | **高** |
| **B5** | 每目标重读源 | `backup_service.py:899` | 每个目标线程独立读源 | 双目标源读 2 次；卡读器成为瓶颈 | **高** |
| **B6** | UI 洪泛 | `checksum_service.py:246-247`；`backup_view.py:1211-1217` | 每 4 MB 回调一次；每文件 `_log()` 追加一行 | 4 TB ≈ 100 万次信号；日志框无限增长，主线程 p99 恶化 | **高** |
| **B7** | 导入固定 4 线程 + 2 次读 | `App/__init__.py:282`；`media_import_service.py:295, 412, 520` | 哈希与 `copy2` 分开；4 线程封顶 | NVMe/多卡场景无法吃满；复制模式源读 2 次 | **中高** |
| **B8** | 批量入库逐行放大 | `asset_repository.py:117-139` | 每行一次 shot 查询 + FTS 删/插；全部入库在作业末尾 | 40 万文件额外数分钟；崩溃丢失整批 | **中** |
| **B9** | 扫描多次 stat + 全量物化 | `scanner.py:46-71, 105-107`；`backup_service.py:74-84` | `path.is_file()` 再 stat；`scan_source` 再 stat；全量 list + `sorted()` | 200 万文件时元数据面可达数分钟、内存数百 MB | **中** |
| **B10** | IO 原语保守 | `checksum_service.py:237-248` | 4 MB 缓冲、Python 循环、无预分配、无 `fadvise`、无 `pwritev` | 大文件顺序写吞吐打 7–9 折；碎片化 | **中** |
| **B11** | 单文件哈希单线程 | `checksum_service.py:222-249` | 一个文件一个哈希器，单核 | 大 RAW/视频无法利用多核；SHA-256 时 CPU 成为瓶颈 | **中**（换 SHA-256 后变高） |
| **B12** | 64 位哈希 + 缓存键 | `checksum_service.py:51-54, 208-220` | 默认 xxh64；键仅 path+size+mtime_ns | 十亿文件级碰撞概率不可忽略；`touch -r` 可命中过期缓存 | **中**（准确性） |
| **B13** | 无持久化语义 | `checksum_service.py:287-298` | 写完不 `fsync` 即计为成功 | 掉电后最后一段数据可能丢失，但记录显示成功 | **中**（数据安全） |
| **B14** | 独立校验串行 | `backup_service.py:286-326`；`mhl_service.py:233-260` | 逐文件复读、逐条 resolve | 校验阶段无法并行，成为作业尾部长尾 | **中** |

### 3.1 B1 的量化（最关键的发现）

`save()` 的实现是：把 `job.targets`、`failed_files`、**以及 `job._files_cache` 的全部内容**序列化，再整行写入 `backup_jobs`。而 `_copy_to_target` 在每个文件完成、每个失败、每个 pending 变化时都调用 `persist_callback()`。

设文件数 `F`、单条快照记录约 `s ≈ 200–350` 字节：

```
快照总写入量 ≈ s · F² / 2
F = 100,000 → 1.0–1.75 TB
F = 400,000 → 16–28 TB
```

这不仅是磁盘写入，更是 **Python `json.dumps` 的 CPU 时间**（在 GIL 下）与**目标线程持锁排队**。实测 2000 文件 5.88 s 已包含两者；外推 40 万文件 65 h，足以解释"TB 级作业要跑几天"。

> 修复方式不是"少保存几次"，而是**把作业状态从"全量快照"改为"追加式 journal + 汇总行"**（见 8.2）。这是 P0 的第一项。

### 3.2 为什么"加线程"不能解决

- 备份的线程池大小等于目标数，单目标内部没有并发；
- 导入是 4 个线程，但每个线程内部"读→哈希→写"串行，且哈希与拷贝是两次独立读盘；
- 校验缓存与素材入库都在每文件/每批次上做独立事务，写者之间互相排队；
- 因此把 `max_import_workers` 调到 32 只会让争抢更严重，吞吐提升有限，还会放大 B3/B8/B6。

**必须先改结构，再调参数。**

---

## 4. 百倍目标的可达性模型

### 4.1 读写遍数账本

| 角色 | 现状遍数（每 TB 源数据） | 目标遍数 | 说明 |
|---|---|---|---|
| 导入（引用模式） | 源读 1 次 + 缓存写 | 源读 1 次 | 哈希与元数据复用同一缓冲 |
| 导入（复制模式） | 源读 2 次 + 目标写 1 次 + 目标读 1 次（EXIF/校验） | 源读 1 次 + 目标写 1 次 | 边拷边算；EXIF 从内存头解析或延迟 |
| 备份（N 目标） | 源读 N 次 + 目标写 N 次 + 目标读 N 次（校验） | 源读 1 次 + 目标写 N 次 + 目标冷读 N 次（可延迟） | 单读多写扇出 |
| 导入 + 备份（同一次作业） | 源读 2+N 次 | 源读 1 次 | **一次读卡，同时写工作区 + 备份**（最强杠杆） |
| 独立校验 | 目标读 N 次，单流 | 目标读 N 次，并行 + 分块 | 后台限速，不阻塞前台 |
| MHL 交接校验 | 目标读 1 次，单流 | 目标读 1 次，并行 | 同上 |

### 4.2 时间模型

```
T_data   = (字节数 × 读写遍数) / 设备聚合带宽
T_cpu    = 哈希字节数 / 单核哈希吞吐 / 有效并行度
T_meta   = 文件数 × 每文件元数据开销 / 元数据并行度
T_serial = 扫描 + 快照序列化 + 逐文件事务 + UI 阻塞
T_total  = max(T_data, T_cpu) + T_meta + T_serial
```

当前 `T_serial` 在十万文件级远大于 `T_data`；优化后应满足：

```
T_data ≥ 85% × T_total          （数据面主导）
T_cpu  ≤ 30% × T_data           （CPU 不成为短板）
T_meta ≤ 5%  × T_total          （元数据面）
T_serial ≤ 2% × T_total         （串行面）
```

### 4.3 硬件分层与物理上限

| 档位 | 典型配置 | 聚合写带宽 | 可支撑的作业 |
|---|---|---|---|
| T1 单机 | 1× NVMe 源 + 2× NVMe 目标，8–16 核，64 GB | 3–7 GB/s | 4 TB 作业 20–40 分钟 |
| T2 DIT 车 | 4× NVMe RAID0 + 100GbE NAS，16–32 核，128 GB | 8–20 GB/s | 4 TB 作业 5–15 分钟 |
| T3 小型机房 | 2×100GbE / NVMe-oF，64 核，256 GB | 20–40 GB/s | 10 TB 作业 10–20 分钟 |

**物理红线**：单块 SATA SSD 约 0.5 GB/s、单块 NVMe 约 3–7 GB/s、单条 25GbE 约 2.8 GB/s。任何"100×"都必须在"基线被工程放大拖慢"或"增加并行设备"两者之一成立时才可能。方案给出的百倍账本正是按此拆分。

### 4.4 场景推演（示例，需按第 10 章实测校准）

**场景 A：40 万文件 / 4 TB / 2 个 NVMe 目标**

- 现状：快照 65 h + 拷贝（3 遍 × 4 TB，约 1 GB/s）≈ 3.3 h + 逐文件事务/UI ≈ 数小时 → **约 70 h**
- 优化后：源读 4 TB（3 GB/s）+ 目标写 8 TB（7 GB/s）+ 哈希 4 TB（20 GB/s，多核）+ 元数据 40 万文件（16 线程）→ **约 35–45 分钟**
- 提速 **≈ 90–120×**，且不需要换硬件。

**场景 B：3 万文件 / 4 TB 视频 / 2 个 NVMe 目标**

- 现状：快照 4 h + 拷贝/校验 3 遍 × 4 TB（约 0.8–1 GB/s）≈ 4 h → **约 8 h**
- 优化后：数据面 12 TB / 7 GB/s ≈ 29 分钟（源读 1 次 + 写 2 次 + 延迟校验）→ **约 30 分钟**
- 提速 **≈ 16×**；要到 100×，需把目标聚合带宽提到 25 GB/s 以上（T2/T3）。

> 这张表就是"完整方案"的诚实版本：**百倍不是万能承诺，而是有明确适用条件与硬件前提的工程目标。**

---

## 5. 目标架构

### 5.1 总体结构

```
┌──────────────────────────── 控制面（低频、批量） ────────────────────────────┐
│  扫描/规划器       作业编排器         Journal 写入器       UI 聚合器(10Hz)     │
│  (并行 scandir)    (任务图/设备画像)   (批量 upsert)       (字节级进度/ETA)      │
└───────┬───────────────────┬──────────────────┬──────────────────┬───────────┘
        │ 有界队列           │ 有界队列          │ 批量提交          │ 快照
┌───────▼───────────────────▼──────────────────▼──────────────────▼───────────┐
│                          数据面（高频、流水线）                                │
│  读线程池(设备感知) → 分块哈希池(多核) → 扇出写线程池(每目标) → fsync 组提交    │
│        └──────────── 单文件分块 Merkle / 整文件流式摘要 ────────────┘          │
└───────┬──────────────────────────────────────────────────────────────────────┘
        │ 校验任务（可延迟、可限速）
┌───────▼──────────────────────────────────────────────────────────────────────┐
│  校验面：L1 边拷边校验 → L2 冷读校验(后台) → L3 双哈希交付 → L4 周期 scrub     │
└──────────────────────────────────────────────────────────────────────────────┘
```

### 5.2 六个组件

1. **扫描/规划器（Scanner/Planner）**
   - 并行目录遍历；每个 `DirEntry` 只取一次 `stat`；
   - 产出不可变 `FileTask`（路径、大小、mtime_ns、ino/ctime_ns、类型、目标相对路径）；
   - 批量查重、批量查缓存、增量判定；
   - 以 2k–8k 为一批流式下发，不物化全量列表。

2. **作业编排器（Orchestrator）**
   - 维护任务图：导入、备份、校验、MHL；
   - 设备画像：源/目标是否 NVMe/SATA/HDD/网络，队列深度，实测带宽；
   - 决定"单读多写"还是"每目标独立读"（见 5.3）；
   - 失败隔离、重试、取消、断点恢复。

3. **数据面（Data Plane）**
   - 有界队列 + 背压；固定大小缓冲池；
   - 读线程 → 哈希池 → 扇出写线程；
   - 预分配目标文件；顺序 `fadvise`；组提交 `fdatasync`；
   - 单文件哈希失败不影响其他文件。

4. **校验面（Verification Plane）**
   - L1：拷贝过程中的分块/整文件哈希（零额外读）；
   - L2：可选的冷读复算（`posix_fadvise(DONTNEED)` 或 Windows `FILE_FLAG_NO_BUFFERING`）；
   - L3：交付级 SHA-256（可与 L1 并行计算）；
   - L4：后台 scrub，按块 Merkle 叶子抽样/全量，记录 `last_verified_at`。

5. **持久面（Journal/Manifest）**
   - 追加式 `backup_file_progress` 表：每个（作业, 目标, 相对路径）一行；
   - 每 1 s 或 1000 条批量 upsert；作业汇总行 1 Hz 更新；
   - 完成时只写一次最终 manifest（可外置为 `.ascmhl/*.xml` + `.dit-manifest.json`）；
   - 崩溃恢复只读"未完成"行。

6. **控制面（Control Plane）**
   - UI 只接收 10 Hz 聚合快照；
   - 日志环形缓冲（默认 5000 行）+ 全量写文件；
   - 表格模型批量 `dataChanged`，不逐行刷新。

### 5.3 单读多写扇出的策略

```
读线程：读一块 → 计算哈希 → 放入每个目标的写队列（有界）
写线程（每目标）：取出 → pwritev → 完成计数
```

- **背压模式（默认）**：任一目标队列满则读线程等待。保证源只读 1 次，源设备最省；适合读卡器/慢源。
- **独立模式**：每目标独立读源。总吞吐可能更高（源足够快时），但源读 N 次；适合 NVMe 源 + 高速目标。
- **自适应**：若实测源带宽 > 2 × min(目标带宽)，切换独立模式；否则背压模式。
- **同卷优化**：目标与源在同一支持 reflink/clone 的文件系统（APFS `clonefile`、ReFS block clone、Btrfs `FICLONE`）时，直接克隆 + 只校验源一次；跨卷自动回退到流式扇出。

### 5.4 并发拓扑建议

| 设备类型 | 读线程 | 每目标写线程 | 队列深度 | 块大小 |
|---|---|---|---|---|
| NVMe SSD | 8–16 | 8–16 | 32–128 | 4–8 MiB |
| SATA SSD | 4–8 | 4–8 | 16–32 | 4 MiB |
| HDD（顺序） | 1 | 1 | 2–4 | 16–32 MiB |
| USB 读卡器 | 1–2 | — | 2–4 | 4–8 MiB |
| SMB/NFS | 8–32 | 8–32 | 32–64 | 1–4 MiB |

> HDD 切忌多流随机读；网络目标要注意 SMB 单连接窗口，必要时多连接。

---

## 6. 多核并行校验设计

### 6.1 算法选型

| 算法 | 单核吞吐（量级） | 摘要长度 | 抗碰撞性质 | ASC MHL 兼容 | 建议用途 |
|---|---|---|---|---|---|
| XXH64 | 10–20 GB/s | 64 bit | 非密码学，生日界低 | **原生 `xxh64`** | MHL 输出、兼容旧资产 |
| **XXH3-128** | 15–30 GB/s | 128 bit | 非密码学，128 位碰撞界 | 需扩展映射 | **默认摄入校验** |
| BLAKE3 | 3–8 GB/s/核，可多核树式扩展 | 256 bit | 密码学级 | 需扩展 | 大文件、交付、并行友好 |
| SHA-256 | 0.5–2 GB/s（SHA-NI 更快） | 256 bit | 密码学级 | 可选扩展 | 归档/交付清单 |
| MD5 | 0.4–0.7 GB/s | 128 bit | 已破，仅检错 | 原生 `md5` | 兼容遗留清单 |

**推荐组合**：
- 摄入口径默认 **XXH3-128**（速度接近 xxh64，碰撞界 128 位）；
- 交付口径追加 **SHA-256** 或保留 **XXH64** 以兼容 MHL 工具链；
- 每个资产在 `checksum_algorithm` 字段记录算法，manifest 记录算法与分块参数，禁止"同字段混算法"。

**为什么必须升级到 128 位**：随机碰撞概率近似 `F² / 2^(b+1)`。

| 文件数 F | 64 位碰撞概率 | 128 位碰撞概率 |
|---|---|---|
| 40 万 | ≈ 4.3×10⁻⁹ | ≈ 6×10⁻²⁸ |
| 10 亿 | ≈ 2.7×10⁻² | ≈ 1.5×10⁻²¹ |

40 万文件时 64 位"够用但不优雅"；到十亿级（长期素材库/多项目累计）必须 128 位。

### 6.2 单文件分块 Merkle（多核关键）

把文件切成固定大小的块（建议 8 MiB，可配 1–64 MiB），块内哈希可并行，叶子摘要再两两合并成 Merkle 根：

```
文件 → [块0][块1][块2]...[块n]
        │     │     │       │
      h0    h1    h2  ...  hn      （N 个线程并行）
        └──┬──┘     └──┬──┘
          h01         h23    ...    （树式合并）
             └────┬────┘
                根（文件摘要）
```

性质：

- **与线程数无关的确定性**：相同块大小与树规则，无论 1 线程还是 64 线程，根相同；
- **可定位损坏块**：叶子摘要写入 manifest（高保障级别），校验时可只复算可疑块；
- **可断点续验**：块位图记录已验证块；
- **可修复**：多副本时按块从完好副本修复；
- **天然多核**：块级任务投递到哈希线程池，GIL 在大块 C/Rust 扩展中释放。

实现要点：

- 共享一个只读 fd，使用 `os.pread(fd, size, offset)`（线程安全），避免每块 `open`；
- 缓冲池复用 `bytearray`，减少分配与缺页；
- 末尾块按实际长度哈希，并记录 `leaf_count`，避免歧义；
- 树合并用 `xxh3_128(left || right)`，最后奇数节点**上提**而非复制，规则写入 manifest 版本；
- 整文件摘要用于兼容 MHL 时，可在写线程里串行更新一个 `xxh64` 哈希器——xxh64 单核 10 GB/s 已高于设备带宽，不构成瓶颈。

### 6.3 线程数与块大小公式

```
哈希线程数  H = clamp(ceil(B_aggregate / B_hash_per_core), 2, cores)
IO 线程数    W = clamp(ceil(B_device × 8), 4, 64)          # NVMe 经验值
内存预算     M = W × 2 × chunk_size × 1.25                 # 读+写+合并
```

示例：目标聚合 20 GB/s、XXH3 单核 20 GB/s → 理论 1 个哈希线程即可；但为保证流水线不抖动，取 `H = 4–8`。若改用 SHA-256（单核 1 GB/s），20 GB/s 需要 20 个哈希线程——这解释了"换 SHA-256 必须多核"。

**小文件策略**：文件小于 2×块大小时不拆块（拆分开销大于收益），直接整文件哈希；大量小文件时用"文件级并行"而非"块级并行"，避免任务爆炸。

### 6.4 Python 层面的并发正确性

- `xxhash`、`hashlib`、`blake3` 的底层实现对大块 `update` 通常释放 GIL；需在目标版本上用 2–4 线程实测确认（本机无 xxhash，无法验证）。
- 避免在 Python 层逐字节处理；用 `memoryview`/`mmap` + 大块 `read`。
- IO 用线程而非进程：共享页缓存、避免序列化与重复打开文件。
- **CPU 密集型元数据**（rawpy 全量解码、Pillow 大图、MediaInfo）应放入**独立进程池**，与 IO/哈希线程隔离；缩略图线程池降到 2 线程并让位于前台作业。
- 数据库写入统一走**单写线程 + 批量提交**，避免多线程抢 WAL 写锁（当前每文件两次写事务正是反例）。

### 6.5 与拷贝融合

```
for chunk in reader:                # 1 次读盘
    hash_chunk_async(chunk)          # 投递哈希池
    for target in targets:           # 扇出
        target.write(chunk)          # pwritev，预分配
```

- 读、哈希、写三阶段用有界队列重叠；
- 哈希结果按块序号回填；文件结束时统一合并 Merkle 根；
- 写失败只影响该目标，不影响其他目标与源读取；
- 取消检查放在"块边界"，响应时间 < 1 个块。

### 6.6 顺序与随机

- NVMe：多文件并行能填满队列；每文件分块并行也能提高单文件吞吐；
- HDD：必须保持**单流顺序**；并发会让磁头寻道，吞吐可能下降 5–10 倍。调度器要根据 `rotational` 标志自动降并发；
- 网络：并发流可绕过单连接窗口限制，但要注意交换机与 NAS 的并发上限，避免"越并越慢"。

---

## 7. 校验速度与准确性的协同（不是二选一）

### 7.1 错误模型

| 错误类型 | 可被什么发现 | 说明 |
|---|---|---|
| 长度变化/截断 | 文件大小 | 最便宜，必须首先比对 |
| 随机位翻转（写入路径/介质） | 128 位哈希（漏检 2⁻¹²⁸） | L1 边拷边算即可覆盖 |
| 整段零填充/丢块 | 分块 Merkle 叶子 | 能定位到块 |
| 静默介质劣化（写后数周） | 只有"冷读复算"或 scrub 能发现 | 写完立刻读多半命中页缓存，**不构成介质校验** |
| 缓存键过期（同大小同 mtime 换内容） | 键加入 ctime/inode；或强制绕过缓存 | 当前键只有 path+size+mtime_ns |
| 掉电丢尾 | `fdatasync`/`F_FULLFSYNC` 后才标记完成 | 当前写完即标记成功 |

### 7.2 五级校验（按成本/覆盖排序）

| 级别 | 动作 | 额外 IO | 额外 CPU | 覆盖 | 适用 |
|---|---|---|---|---|---|
| **L0** | 大小 + mtime 比对 | 0 | ≈0 | 截断/明显变更 | 所有文件，永远开启 |
| **L1** | 边拷边算（整文件或分块 Merkle） | 0 | 低（xxh3 多核） | 100% 写入路径错误 | **默认** |
| **L2a** | 写完从页缓存复读比对 | +1 次读（缓存命中快） | 低 | 写路径/逻辑错误 | 高价值素材 |
| **L2b** | 冷读复算（drop cache / 无缓冲） | +1 次真实读 | 低 | 介质/链路错误 | 交付前、抽检、后台 scrub |
| **L3** | 追加 SHA-256（可并行） | 0 | 中 | 密码学级、交付审计 | 母版/交付 |
| **L4** | 周期 scrub（按块抽样 + 全量轮转） | 后台限速 | 低 | 静默劣化 | 长期归档 |

**默认策略**：L0 + L1 全量；L2b 不在拷贝后立即做，而是交给后台 scrub 按速率轮转；交付/母版加 L3；对代理/小文件只做 L0+L1+L4 抽样。

### 7.3 准确性不被牺牲的证据

- L1 的 128 位摘要把"写入路径随机错误"漏检压到 `2⁻¹²⁸`；
- 分块 Merkle 增加"定位能力"，不是替代整文件摘要；
- 冷读校验不在热路径上做，但通过后台 scrub **最终覆盖全部数据**；
- 掉电语义通过"数据 `fdatasync` + 目录项 `fsync` + journal 提交"三件事的顺序保证；
- 所有降级（跳过 L2b、抽样 scrub）都写入报告，用户可见，不静默。

### 7.4 自适应控制器（"平均发展"的工程化）

输入：

- 设备画像（是否 SSD、SMART/健康状态、历史错误率）；
- 实测带宽与 CPU 负载；
- 资产分级（母版/主镜次/代理/交付）；
- 运行中异常事件（哈希不一致、重试、超时、网络重传）。

输出（每个资产类别一套策略）：

```
if 资产是母版 or 交付:
    L1 + L3 + 完成后 L2b + manifest SHA-256
elif 资产是主镜次:
    L1 + 后台 L2b（24h 内）+ scrub
else:  # 代理/预览
    L1 + scrub 抽样(10%)
if 设备最近 7 天出现哈希不一致 or SMART 告警:
    全局升级一级，并立即安排全量 scrub
if CPU 利用率 > 85% 且 数据面是瓶颈:
    暂缓 L3，保留 L1，避免校验拖慢拷贝
```

控制器每 5 秒评估一次，策略变更写入审计日志；任何"降级"都需要显式配置，默认不降级。

### 7.5 校验缓存准确性修正

当前缓存键：`path + size + mtime_ns + algorithm`。风险：内容变了但 size/mtime 不变（`touch -r`、某些网络文件系统、`rsync --times`）。

修正：

1. 键加入 `st_ino` 与 `st_ctime_ns`（POSIX 上用户不可随意设置 ctime；Windows 取变更时间）；
2. 对网络文件系统/不支持 ctime 的目标，退化为"size+mtime+首尾 64 KiB 指纹"；
3. 校验/交付路径继续强制绕过缓存（现状 `verify_file` 已如此，保留）；
4. 命中时**不再写 `accessed_at`**，改内存 LRU + 定时批量回写。

### 7.6 持久化语义

| 阶段 | 动作 | 目的 |
|---|---|---|
| 写完单个文件 | `fdatasync`（或按 1 s/64 文件组提交） | 数据落盘 |
| 重命名临时文件 | 之后 `fsync` 父目录（POSIX） | 目录项持久 |
| journal 提交 | 批量 `COMMIT` | 恢复点 |
| macOS 关键交付 | `fcntl(F_FULLFSYNC)`（批量、低频） | 真正掉电安全 |
| 完成后 | 写 manifest（可选外置 XML） | 交付与审计 |

> 注意：`synchronous=NORMAL` 的 WAL 在掉电时可能丢最后若干事务，但不会损坏数据库。**"文件已校验"与"已持久化"必须是两个状态**，当前实现把两者混为一谈。

### 7.7 故障注入测试矩阵（验收准确性）

| 注入 | 期望 |
|---|---|
| 目标文件随机位翻转 | 校验必须发现，定位到块 |
| 截断 1 字节 | 大小或哈希发现 |
| 尾部零填充 | 哈希/块摘要发现 |
| 目标同名替换（同大小同 mtime） | 强制复算发现；缓存键测试不命中 |
| 拷贝中 kill -9 | 重启后 journal 恢复，无重复/漏拷 |
| 网络中断 30 s | 重试成功或明确失败，无静默成功 |
| 目标盘写满 | 预分配失败，干净回滚，不留半成品 |
| 源卡拔出 | 该文件失败，其他继续，作业标记 partial |
| 人为把 journal 写坏 | 启动自检修复或明确告警 |

**验收口径**：注入错误检出率 100%，误报 0，崩溃恢复损失 ≤ 1 个文件或 ≤ 2 s 工作量。

### 7.8 MHL 兼容策略

- 现状只映射 `xxh64`/`md5`（`mhl_service.py:31-39`），且校验串行；
- 建议：**MHL 默认仍输出 `xxh64`**，同时内部使用 XXH3-128 分块 Merkle；
- 若交付方工具支持，追加 `sha256`/`xxh128` 映射，并在 `<hashlist>` 中显式记录算法与分块参数；
- 解析端保持宽容：未知算法标记 `skipped`，不静默当作通过；
- 为旧资产保留原算法，不批量重算；新资产按新策略写入。

---

## 8. 逐链路改造清单（可落地）

### 8.1 导入（`Services/media_import_service.py`）

**改造目标**：流式、边拷边算、批量提交、元数据延迟。

1. 用 `scan_files_stream()` 替换"全量 list + sorted"：每 2000 个文件一批下发；
2. 复制模式下改用 `copy_and_hash()`（边读边算边写），删除"先哈希再 `shutil.copy2`"；
3. 线程数改为自动：`max(4, min(32, ceil(源带宽 / 单线程有效带宽)))`，并允许配置覆盖；
4. EXIF 优先从已读入的首块内存解析（JPEG/RAW 头），解析失败再回退到读文件；
5. 视频元数据（MediaInfo）移到独立低优先级进程池，入库后异步回填；
6. 每 2000 个文件或 2 s 提交一次 `add_media_assets_batch`（当前是作业末尾一次性提交）；
7. 失败重试与取消按文件隔离，取消后不再收集结果（现状已部分具备）。

**验收**：复制模式源读次数 = 1；崩溃最多丢一批（≤ 2000 文件）；4 TB 导入元数据面占比 < 5%。

### 8.2 备份（`Services/backup_service.py` + `backup_job_repository.py`）

**P0：消灭 O(N²)**

新增表（migration v12）：

```sql
CREATE TABLE IF NOT EXISTS backup_file_progress (
    job_id      TEXT NOT NULL,
    target_path TEXT NOT NULL,
    relative    TEXT NOT NULL,
    size        INTEGER NOT NULL,
    mtime_ns    INTEGER,
    checksum    TEXT,
    status      TEXT NOT NULL,   -- pending/copying/done/failed/verified
    error       TEXT,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (job_id, target_path, relative)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_bfp_job_status
    ON backup_file_progress(job_id, status);
```

- 把 `_copy_to_target` 里的 `persist_callback()` 改为 `journal.record(...)`（内存队列）；
- `JournalWriter` 每 1 s 或 1000 条批量 upsert，单写线程提交；
- 作业汇总（完成数/字节数/状态）以 1 Hz 更新 `backup_jobs` 一行，**不再重写 `snapshot_json`**；
- 完成时写一次最终 manifest；`load_job()` 从 journal 恢复未完成项；
- 兼容旧数据：旧 `snapshot_json` 在首次加载时惰性导入 journal，之后不再使用。

**P1：数据面并行 + 单读多写**

- 每目标从"1 个串行线程"改为"有界队列 + W 个写线程"；
- 增加扇出协调器：源读一次，哈希一次，广播到各目标队列；
- 慢目标触发背压；超过阈值可切换"独立读"模式（配置项）；
- 目标文件预分配（`posix_fallocate`/`F_PREALLOCATE`/`SetFileInformationByHandle`），写临时名，完成后 `rename`；
- 设备画像决定 W 与块大小（5.4 表）。

**P2：校验分级**

- L1：边拷边算，删除"立即整文件复读"作为默认；
- L2a/L2b 改为可选/后台任务；
- `verify_source_reread` 保留为显式高危选项；
- 组提交 `fdatasync` + 目录 `fsync`，完成后才标记 `verified`。

**P3：断点与恢复**

- 大文件写入 `.dit-part` 临时文件 + 块位图（journal 额外列或旁路文件）；
- 恢复时从最后一个完整块继续（需与 Merkle 叶子对齐）；
- 失败文件清理临时文件，避免残留。

### 8.3 独立校验（`verify_backup`、`mhl_service`）

- `verify_backup`：按目标/文件分片投递到校验池，结果批量汇总；进度 10 Hz；
- `verify_against_mhl`：解析一次清单，缓存 `root.resolve()` 与父目录；文件校验并行；未知算法明确跳过；
- 新增 `last_verified_at`、`verify_level`、`verify_result` 字段，供 scrub 与报告使用；
- scrub 限速（例如不超过设备带宽 20%），可暂停/恢复。

### 8.4 数据库（`database_service.py`）

PRAGMA 建议：

```sql
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA cache_size=-262144;        -- 256 MB
PRAGMA mmap_size=2147483648;      -- 2 GB（注意 32 位/受限环境回退）
PRAGMA temp_store=MEMORY;
PRAGMA wal_autocheckpoint=4000;
PRAGMA journal_size_limit=67108864;
PRAGMA busy_timeout=30000;
PRAGMA optimize;                  -- 关闭前
```

- **单写线程**：所有写操作经队列串行化，避免多线程争 WAL 写锁；
- 批量大小 500–2000；FTS 大批量导入时先关闭逐行同步、结束后一次性重建（或 `executemany` 批量写 FTS）；
- `_ensure_shot_id` 改为进程内缓存 + 批量插入缺失 shot；
- 校验缓存：批量 `put`、内存 LRU 记录访问时间、定时回写；**删除命中时的 UPDATE**；
- 新增 `backup_file_progress`、资产校验字段、校验缓存键字段（`ino`、`ctime_ns`）。

### 8.5 扫描（`Utils/scanner.py`）

- `_iter_scan_paths` 改为返回 `DirEntry` 或轻量元组：`(path_str, size, mtime_ns, ino, is_dir)`；
- 删除 `_is_visible_file()` 里的额外 `path.is_file()`；用 `entry.is_file(follow_symlinks=False)`；
- `BackupService.scan_source` 直接复用扫描结果，不再二次 `stat`；
- 并行遍历：按顶层目录分片，8–16 线程；批量 4k 下发；
- 不全局排序；仅在 UI 需要时按目录排序；
- 符号链接策略显式化（默认跳过，避免重复与环路）；
- Windows 长路径加 `\\?\` 前缀；Unicode NFC/NFD 归一化策略写入规划器。

### 8.6 UI（`Views/backup_view.py`、`Views/media_import_view.py`、`Views/Widgets/task_view_model.py`）

- 进度聚合器：维护 `bytes_done / bytes_total / files_done / per_target`，每 100 ms 发一次信号；
- 进度条按字节，文件数只作辅助；ETA 用 30 s EWMA；
- 日志环形缓冲 5000 行，超出丢弃最旧；完整日志写文件；
- 表格/列表用模型批量刷新，避免逐行 `append`；
- 缩略图池限制为 2 线程并在作业期间暂停；
- 主线程只做渲染，任何 `json.dumps`/DB/哈希都不在主线程。

### 8.7 配置与依赖

新增配置（`App/__init__.py`）：

```python
# 数据面
io_read_workers: int = 0            # 0 = 按设备自动
io_write_workers_per_target: int = 0
io_chunk_size: int = 8 * 1024 * 1024
io_buffer_pool_mb: int = 2048
copy_fanout_mode: str = "auto"      # auto | backpressure | independent
preallocate_targets: bool = True

# 校验
default_checksum_algorithm: str = "xxh3_128"
mhl_checksum_algorithm: str = "xxh64"
hash_workers: int = 0               # 0 = 自动
verify_level: str = "L1"            # L0/L1/L2a/L2b/L3
scrub_enabled: bool = True
scrub_bandwidth_limit_mbps: int = 200

# 持久化
journal_flush_interval_ms: int = 1000
journal_batch_size: int = 1000
fsync_mode: str = "group"           # none | group | per_file | full

# UI
progress_interval_ms: int = 100
log_ring_lines: int = 5000
```

依赖：`xxhash>=3.8`（已具备 xxh3）、可选 `blake3`；新增依赖需补 PyInstaller hidden imports 与三平台打包验证。

---

## 9. 分阶段实施路线（按依赖顺序，不含工期）

| 阶段 | 范围 | 主要改动 | 预期累计收益 | 风险 | 退出标准 |
|---|---|---|---|---|---|
| **P0 止血** | 消除 O(N²) 与 UI 洪泛 | journal 表 + 批量提交；进度 10 Hz；日志环形；校验缓存批量写、去命中 UPDATE | 5–20×（文件数越多越高） | 低 | 40 万文件快照开销从小时级降到秒级；现有测试全绿 |
| **P1 数据面并行** | 单流 → 设备并行 + 单读多写 | 写线程池、扇出协调器、预分配、块/线程自动配置 | 累计 15–40× | 中 | 目标写带宽 ≥ 设备 70%；源读 1 次 |
| **P2 校验架构** | 128 位 + 分块 Merkle + 多核 | XXH3-128、块哈希池、manifest、算法字段 | 累计 20–50×；CPU 不再短板 | 中 | 大文件单文件吞吐随核数提升；摘要可复现 |
| **P3 校验分级** | 速度/准确性协同 | L0–L4、组提交 fsync、后台 scrub、故障注入 | 累计 25–60×；准确性可证明 | 中高 | 注入错误 100% 检出；L1 开销 ≤ 5% |
| **P4 规模化** | 扫描/DB/元数据/百万文件 | 流式扫描、单写线程、FTS 批量、进程池隔离 | 累计 40–100× | 中 | 200 万文件内存 < 2 GB；元数据面 < 5% |
| **P5 硬件与编排** | 多设备/多卡/多作业 | 设备画像、多作业调度、网络多流、同卷 clone | 100×+（视硬件） | 中 | 聚合带宽 ≥ 85% 理论值；多卡并行不互相拖慢 |

> 顺序理由：P0 不改变校验语义，先拿最大收益；P1 才需要重写数据面；P2/P3 会改变摘要格式与 manifest，必须在前两步稳定后做；P4 是规模化的最后一公里；P5 是硬件与编排。

---

## 10. 基准与验收

### 10.1 基准矩阵

| 维度 | 取值 |
|---|---|
| 文件大小分布 | 4 KiB / 1 MiB / 10 MiB / 100 MiB / 4 GiB |
| 文件数 | 1k / 10k / 100k / 1M |
| 数据量 | 100 GB / 1 TB / 4 TB |
| 源 | NVMe / USB 读卡器 / SMB / NFS |
| 目标 | 单 NVMe / 双 NVMe / 4×RAID0 / 100GbE |
| 目标文件系统 | APFS / NTFS / exFAT / ext4 / XFS / ZFS |
| 校验级别 | L0 / L1 / L2a / L2b / L3 |
| 目标数 | 1 / 2 / 4 |

### 10.2 采集指标

- 墙钟、GB/s、files/s、每阶段耗时；
- CPU 利用率、每核占用、GIL 等待（py-spy）；
- IO：`iostat -x` 的 `r/s w/s await aqu-sz %util`、队列深度；
- 页缓存命中率、`fadvise` 效果；
- 数据库：提交次数/s、WAL 增长、单次事务 p99；
- UI：事件循环 p99 滞后、日志行数、内存；
- 峰值 RSS、缓冲池占用；
- 校验：覆盖率、误报/漏报、恢复点。

### 10.3 建议新增基准工具

在 `build/` 下新增 `benchmark_throughput.py`（独立数据库/独立临时目录，不碰应用数据）：

```bash
python build/benchmark_throughput.py \
  --dataset video --bytes 4TB --files 30000 \
  --source /mnt/card --targets /mnt/b1 /mnt/b2 \
  --verify-level L1 --fanout auto --json /tmp/bench.json
```

输出：分阶段耗时、有效带宽、设备利用率、DB 提交统计、UI 滞后、建议并发度。与 `benchmark_database_workloads.py` 共用测量框架。

### 10.4 验收口径（建议写入 CI/交付）

| 项 | 目标 |
|---|---|
| 数据面 | 端到端吞吐 ≥ 85% × min(源带宽, Σ目标带宽) |
| 元数据面 | 40 万文件导入的扫描+DB 时间 ≤ 5% 墙钟 |
| 串行面 | 快照/序列化 ≤ 2% 墙钟；无 O(N²) |
| UI | 事件循环 p99 < 50 ms；日志内存有界 |
| 崩溃恢复 | kill -9 后损失 ≤ 1 文件或 ≤ 2 s/目标 |
| 校验准确性 | 注入故障检出 100%，误报 0 |
| 校验开销 | L1 ≤ 5% 墙钟；L2b 可按计划延后 |
| 兼容性 | 现有 553 项云端测试全绿；MHL 读写不回归 |

### 10.5 回归保护

- 先补测试再改代码：`test_backup_resume.py`、`test_checksum.py`、`test_backup_import_closure.py`、`test_source_reread.py`、`test_mhl_service.py`、`test_database.py`；
- 新增标记 `@pytest.mark.perf`，CI 只在自托管 NVMe runner 上跑；单元测试用 mock 时钟与临时目录验证逻辑；
- 每次 PR 必须附基准对比（前后吞吐、DB 提交数、UI 滞后），否则不合并。

---

## 11. 风险、边界与运维注意事项

### 11.1 物理与系统边界

- **单设备带宽**：任何方案都无法突破；100× 只在基线被工程放大或增加并行设备时成立。
- **USB/雷雳读卡器**：源端常是瓶颈（0.3–3 GB/s），单读多写收益最大。
- **HDD**：必须单流顺序；多线程会因寻道变慢。
- **SMB/NFS**：单连接窗口限制；需多流；注意 NAS 端缓存"假成功"（写完未落盘）。
- **文件系统**：
  - FAT32 单文件 4 GiB 上限——必须在预检阶段阻止；
  - exFAT 的 mtime 粒度粗（约 10 ms/2 s），增量判定不可依赖 mtime，需用大小+哈希；
  - APFS 仅元数据校验，不含用户数据校验；
  - ReFS 完整性流、ZFS/Btrfs 数据校验可作为 L2 的补充，但不能替代清单哈希；
  - Windows 长路径、Unicode NFC/NFD、大小写不敏感导致的同名冲突，需要在规划器统一处理。
- **杀毒/索引**：Windows Defender 实时扫描可让写入吞吐减半，交付机应加排除项；Spotlight 索引同理。
- **掉电语义**：`F_FULLFSYNC` 成本高，必须组提交；不能每个文件都做。
- **热与降速**：长时间满速写入会触发热节流，基准需跑满 10 分钟以上。

### 11.2 兼容与迁移

- 新旧摘要并存：资产记录算法；MHL 默认 `xxh64`；
- 旧 `snapshot_json` 保留只读，新 journal 并行；提供一次性迁移脚本；
- 数据库迁移必须可回滚（现有 `_backup_before_migration` 机制可复用）；
- PyInstaller 新依赖需三平台打包冒烟。

### 11.3 运维建议

- 作业前：空间预检（含 5% 余量）、inode 检查、目标可写性、文件系统类型与单文件上限、SMART 状态；
- 作业中：设备队列深度/温度/重传统计；慢目标告警；
- 作业后：manifest 归档、失败清单可导出、scrub 排期；
- 交付：MHL + 校验报告 + 校验级别说明。

---

## 12. 交付物清单与建议下一步

### 12.1 交付物

1. **本方案文档**（现状、架构、路线、验收）；
2. **P0 补丁**：journal 表 + 批量写入 + UI 10 Hz + 校验缓存批量化；
3. **P1 数据面模块**：`Services/io/pipeline.py`（读/哈希/扇出写/背压）、`Services/io/device_profile.py`；
4. **P2 校验模块**：`Services/checksum/merkle.py`（分块并行）、算法注册表、manifest 版本；
5. **P3 校验策略**：`Services/verification/policy.py`（L0–L4、自适应控制器）、故障注入测试；
6. **P4 元数据面**：流式扫描、单写线程 DB、FTS 批量、进程池隔离；
7. **基准工具**：`build/benchmark_throughput.py` + 基线报告；
8. **迁移脚本**：journal、缓存键、资产校验字段；
9. **测试**：现有测试适配 + 注入测试 + `perf` 标记。

### 12.2 建议的前三步

1. **测基线**：用第 10 章矩阵各跑一次，记录"数据面 / 元数据面 / 串行面"占比，确认百倍空间主要在哪一层；
2. **落 P0**：journal + 批量事务 + UI 聚合，先在不改变摘要与校验语义的前提下拿到 5–20×，同时补齐回归测试；
3. **再动数据面**：按设备画像实现单读多写与设备级并行，用基准证明"目标带宽利用率 ≥ 70%"，然后才引入 128 位/分块 Merkle。

---

## 附录 A：关键公式

```
吞吐利用率      U = TP / min(B_source, Σ B_target)
碰撞概率        P ≈ F² / 2^(b+1)                  （b = 摘要位数）
未检出错误概率  P_undetected ≈ 2^(-b)              （随机错误，单次校验）
抽样检出概率    P_detect = 1 - (1-p)^k             （p = 块抽检比例，k = 损坏块数）
哈希线程数      H = ceil(B_aggregate / B_hash_per_core)
内存预算        M ≈ W × 2 × chunk × 1.25
端到端时间      T = max(T_data, T_cpu) + T_meta + T_serial
```

## 附录 B：建议的 journal 写入伪代码

```python
class JournalWriter:
    def __init__(self, db, job_id, flush_ms=1000, batch=1000):
        self.db, self.job_id = db, job_id
        self.buf, self.flush_ms, self.batch = [], flush_ms, batch
        self.last = time.monotonic()

    def record(self, target, relative, size, mtime_ns, status,
               checksum="", error=""):
        self.buf.append((self.job_id, target, relative, size, mtime_ns,
                         checksum, status, error, now_local().isoformat()))
        if len(self.buf) >= self.batch or \
           (time.monotonic() - self.last) * 1000 >= self.flush_ms:
            self.flush()

    def flush(self):
        if not self.buf:
            return
        with self.db.transaction() as conn:
            conn.executemany(
                """INSERT INTO backup_file_progress
                   (job_id, target_path, relative, size, mtime_ns,
                    checksum, status, error, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(job_id, target_path, relative)
                   DO UPDATE SET status=excluded.status,
                                 checksum=excluded.checksum,
                                 error=excluded.error,
                                 updated_at=excluded.updated_at""",
                self.buf,
            )
        self.buf.clear()
        self.last = time.monotonic()
```

## 附录 C：分块 Merkle 伪代码（并行、确定性）

```python
CHUNK = 8 << 20

def _leaf(fd, offset, size):
    data = os.pread(fd, size, offset)          # 线程安全
    return xxhash.xxh3_128(data).digest()

def _combine(left, right):
    h = xxhash.xxh3_128()
    h.update(left)
    h.update(right)
    return h.digest()

def file_merkle(path, pool, chunk=CHUNK):
    fd = os.open(path, os.O_RDONLY)
    try:
        size = os.fstat(fd).st_size
        ranges = [(off, min(chunk, size - off))
                  for off in range(0, size, chunk)] or [(0, 0)]
        leaves = list(pool.map(lambda r: _leaf(fd, *r), ranges))
    finally:
        os.close(fd)
    while len(leaves) > 1:                      # 奇数节点上提，不复制
        nxt = []
        for i in range(0, len(leaves) - 1, 2):
            nxt.append(_combine(leaves[i], leaves[i + 1]))
        if len(leaves) % 2:
            nxt.append(leaves[-1])
        leaves = nxt
    return leaves[0].hex(), len(ranges)
```

> 规则（块大小、是否上提、摘要算法、版本）必须写入 manifest，并与校验端严格一致；否则不同并发度会得到不同结果。

## 附录 D：证据索引

| 结论 | 代码位置 |
|---|---|
| 每文件保存全量快照 | `Services/backup_service.py:935-936, 973-977`；`Services/repositories/backup_job_repository.py:14-54` |
| 单目标单流 | `Services/backup_service.py:438-456, 809-970` |
| 拷贝后整文件复读 | `Services/backup_service.py:915-929` |
| 每目标重读源 | `Services/backup_service.py:899` |
| 校验缓存逐文件事务/命中即写 | `Services/repositories/checksum_cache_repository.py:24-44, 65-81` |
| 导入固定 4 线程、哈希与拷贝分离 | `App/__init__.py:282`；`Services/media_import_service.py:295, 412, 520` |
| 批量入库逐行 FTS/shot | `Services/repositories/asset_repository.py:117-139` |
| 扫描多次 stat / 全量排序 | `Utils/scanner.py:46-71, 105-107`；`Services/backup_service.py:74-84` |
| 4 MB 缓冲、无预分配 | `Services/checksum_service.py:237-248` |
| 64 位默认、缓存键缺 ctime/inode | `Services/checksum_service.py:51-54, 208-220` |
| 独立校验串行 | `Services/backup_service.py:286-326`；`Services/mhl_service.py:233-260` |
| UI 每 4 MB/每文件回调 | `Services/checksum_service.py:246-247`；`Views/backup_view.py:1211-1217` |
| DB PRAGMA 现状 | `Services/database_service.py:91-103` |
| MHL 仅支持 xxh64/md5 | `Services/mhl_service.py:31-39` |
