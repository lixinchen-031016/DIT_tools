# DIT 工作站多核多线程导入 / 校验 / 备份优化报告

> 分析对象：`https://github.com/lixinchen-031016/DIT_tools`
> 代码版本：`81e360cf0fb4fd0d9355758647efab0713e5fd10`（2026-12-16）
> 分析环境：Linux 5.15，2 vCPU，Python 3.14.8，xxhash 3.6.0，虚拟磁盘
> 报告性质：静态代码分析 + 独立基准测量 + 改造方案；**本轮未修改代码库**（工作区保持干净）

---

## 0. 执行摘要

### 0.1 结论

1. **多核多线程能加速，但不是"无脑加线程"**。当前默认校验算法是 XXH64，单核实测已达 2.4 GB/s，瓶颈在磁盘/页缓存/每文件开销，不在 CPU；此时把校验线程从 1 加到 8，实测只有 **1.07×**。
2. **CPU 受限的校验（MD5 / SHA-256 / 交付级哈希）能明显受益**。同一数据集上 MD5 从 1 线程到 2/4/8 线程实测 **1.34× / 1.38× / 1.46×**（2 vCPU 上限决定），生产 8–16 核可到 4–8×。
3. **比"加线程"收益更大的是消除串行放大**。备份每完成 1 个文件就重写全量快照，实测 1200 个文件耗时 7.13 s，外推 10 万文件 **13.8 h**、40 万文件 **220 h**，且不含文件拷贝。这是 TB 级作业的第一瓶颈。
4. **单目标备份的"文件级并行"有效但有阈值**。16 个 8 MB 文件：串行 0.95 s，4 线程 0.34 s（**2.8×**）；8 线程反而退化到 0.96 s。300 个 128 KB 小文件：串行 0.14 s，4 线程 0.20 s（并行更慢）。必须做**设备感知 + 大小分级**的并发控制。
5. **不要用 Python 循环替换内核拷贝**。实测 24×4 MB：`shutil.copy2` + 哈希副本 315 MB/s，而 `copy_file_with_checksum`（Python 读→哈希→写）只有 106 MB/s。单次读盘的收益被 Python 写路径吃掉了；要做单读多写，应使用原生 C/Rust 管线或保留内核拷贝 + 并行哈希阶段。
6. 因此推荐路线是：**先消除 O(N²) 与串行面（P0），再做批量校验/备份并行（P1），最后做单文件分块多核与原生数据面（P2）**。线程数只是最后一层放大器。

### 0.2 收益预期（按本机实测校准）

| 模块 | 现状 | 多线程/并行化后 | 本机实测或推算 | 生产预期 |
|---|---|---|---|---|
| 批量校验（MD5/SHA-256） | 单线程 | 按核数并行 | 2 核 1.46× | 8–16 核 4–8× |
| 批量校验（XXH64） | 单线程 | 按核数并行 | 1.07× | 1–2×（IO/内存受限） |
| 备份（大文件，单目标） | 1 文件串行 | 4 文件并行 | 2.8× | 2–4×，受目标盘限制 |
| 备份（小文件，单目标） | 1 文件串行 | 4 文件并行 | 0.7×（更慢） | 需批处理/合并，不宜直接并行 |
| 导入（400×256 KB） | 4 线程 | 8/16 线程 | ≈1× | 线程不是瓶颈；需 DB/UI/流水线改造 |
| 备份快照 | 每文件全量 JSON | 追加式 journal | 1200 文件 7.13 s → 秒级 | 10 万文件从 13.8 h 降到分钟级 |
| 单文件大素材（4 GB） | 单线程哈希 | 分块 Merkle 多核 | 依赖核数 | 新算法下 2–8×；XXH64 摘要不可并行 |

> 百倍吞吐不是线程数带来的，而是"消除写放大 + 并行填满设备 + 减少读写遍数"三者叠加；线程只在 CPU 受限阶段有效。

---

## 1. 代码库现状与关键链路

### 1.1 关键模块

| 层 | 文件 | 现状 |
|---|---|---|
| 配置 | `DITWorkstation/App/__init__.py` | `max_import_workers=4`、`checksum_buffer_size=4 MB`、`max_parallel_copies=4`（**未被使用**）、`verify_after_copy=True` |
| 校验 | `Services/checksum_service.py` | XXH64/MD5、4 MB 缓冲、内存 LRU、SQLite 持久缓存、顺序批量校验 |
| 导入 | `Services/media_import_service.py` | 固定 4 线程；复制模式先 `copy2` 再对副本算哈希；全部完成后一次性入库 |
| 备份 | `Services/backup_service.py` | 并行度=目标数；单目标内文件串行；每文件全量快照；拷贝后整文件复读 |
| 备份持久化 | `Services/repositories/backup_job_repository.py` | 每次保存都序列化整个文件清单并整行重写 |
| 校验缓存 | `Services/repositories/checksum_cache_repository.py` | 命中也 `UPDATE accessed_at`；每次写入独立事务 |
| 批量校验 | `Services/checksum_service.py` `verify_files_batch` | 单线程顺序执行 |
| 备份校验 | `Services/backup_service.py` `verify_backup` | 单线程顺序执行 |
| MHL 校验 | `Services/mhl_service.py` `verify_against_mhl` | 单线程顺序执行；每条都 `resolve()` 根目录 |
| 扫描 | `Utils/scanner.py` | 每文件额外 `is_file()`；备份扫描再 `stat()` 一次 |
| UI | `Views/backup_view.py` | 每 4 MB 一次进度信号；每文件追加一行日志 |

### 1.2 导入链路

```
扫描（单线程 scandir，返回全部 Path 并排序）
  → ThreadPool(4)
      每文件：stat → 哈希（读源 1 次）
                    → EXIF/MediaInfo
                    → [复制模式] shutil.copy2（读源 1 次 + 写目标 1 次）
                    → [复制模式] 再对目标副本哈希（读目标 1 次）
  → 全部完成后一次性 add_media_assets_batch()
      每行 shot 查询 + 每行 FTS 删除/插入
  → 写审计日志
```

### 1.3 备份链路

```
scan_source（再次 stat）
  → ThreadPool(max_workers=目标数)
      每目标线程内逐文件串行：
        目标已存在且大小一致 → 读源哈希 + 复读目标哈希 → 跳过
        否则 copy_file_with_checksum（读源 + 写目标 + 哈希）
             → verify_file（整文件复读目标）
             → 每完成 1 个文件：save_backup_job()
                  → json.dumps(整个文件清单) + INSERT OR REPLACE
  → 可选复读源卡
  → finalize 再保存一次
```

---

## 2. 瓶颈分析（按 TB 级影响排序）

| 编号 | 瓶颈 | 代码位置 | 机制 | 影响 |
|---|---|---|---|---|
| B1 | 备份快照 O(N²) | `backup_service.py:935-936, 973-977`；`backup_job_repository.py:14-54` | 每文件完成都序列化全量 `_files_cache` 并整行重写 | 40 万文件约 220 h 纯 DB/序列化 |
| B2 | 单目标单流 | `backup_service.py:438-456, 809-970` | 目标内文件串行；每文件读→哈希→写→复读 | 无法填满 NVMe 队列；大文件吞吐不足 |
| B3 | 每文件 2 次写事务 | `checksum_cache_repository.py:24-44, 65-81` | 缓存命中 `UPDATE`，写入独立事务 | 40 万文件约 80 万次提交 |
| B4 | 拷贝后整文件复读 | `backup_service.py:915-929` | 写完立即全文 `verify_file` | 额外 1 遍目标读；且多为页缓存，不证明落盘 |
| B5 | 每目标重读源 | `backup_service.py:899` | 每个目标线程独立读源 | 双目标源读 2 次，卡读器成瓶颈 |
| B6 | UI 洪泛 | `checksum_service.py:246-247`；`backup_view.py:1211-1217` | 每 4 MB 信号；每文件一行日志 | 主线程事件循环 p99 恶化，日志无界 |
| B7 | 导入固定 4 线程 | `App/__init__.py:282`；`media_import_service.py:295` | 线程数硬编码 | 多核/多卡场景吃不满 |
| B8 | 批量入库逐行放大 | `asset_repository.py:117-139` | 每行 shot 查询 + FTS 删/插；末尾一次性提交 | 大文件数下额外数分钟；崩溃丢整批 |
| B9 | 扫描多次 stat | `scanner.py:46-71, 105-107`；`backup_service.py:74-84` | `path.is_file()` 再 stat；扫描结果再 stat | 百万文件时元数据面显著 |
| B10 | 独立校验串行 | `backup_service.py:286-326`；`mhl_service.py:233-260` | 逐文件复读、逐条 resolve | 校验阶段长尾 |
| B11 | 64 位默认 + 缓存键 | `checksum_service.py:51-54, 208-220` | XXH64；键只有 path+size+mtime | 十亿级碰撞概率不可忽略；`touch -r` 可命中过期缓存 |
| B12 | 无持久化语义 | `checksum_service.py:287-298` | 写完不 `fsync` 即标记成功 | 掉电丢尾但记录显示成功 |

### 2.1 B1 的实测

使用代码库真实 `BackupJobRepository.save()`，1200 个文件、每个文件完成时保存一次：

| 文件数 | 实测耗时 | 外推 10 万文件 | 外推 40 万文件 |
|---|---|---|---|
| 1,200 | **7.13 s** | **13.8 h** | **220.2 h** |

外推仅包含 JSON 序列化与 SQLite 写入，不含任何文件拷贝。该瓶颈在 TB 级作业中会完全掩盖磁盘速度。

### 2.2 多线程的真实效果（本机实测）

> 测量口径：当前 `verify_files_batch` 是串行实现；下表用同一批文件、同一 `ChecksumService` 模拟"每对文件作为一个任务"的并行版本，用于评估并行化收益，而不是声称代码已经并行。

**测试方法**：64 个 8 MB 文件，源/目标用硬链接（内容相同），每对文件各哈希一次，总读取 1 GB；页缓存预热；每个配置跑 3 次取中位数。

| 线程数 | MD5 耗时 | MD5 吞吐 | MD5 加速 | XXH64 耗时 | XXH64 吞吐 | XXH64 加速 |
|---|---|---|---|---|---|---|
| 1 | 2.152 s | 476 MB/s | 1.00× | 0.422 s | 2,428 MB/s | 1.00× |
| 2 | 1.605 s | 638 MB/s | **1.34×** | 0.440 s | 2,327 MB/s | 0.96× |
| 4 | 1.555 s | 659 MB/s | **1.38×** | 0.430 s | 2,379 MB/s | 0.98× |
| 8 | 1.470 s | 696 MB/s | **1.46×** | 0.393 s | 2,607 MB/s | **1.07×** |

结论：

- MD5/SHA-256 这类 CPU 受限算法，多线程有效；2 vCPU 上 1.46× 已接近上限；
- XXH64 单核已经比页缓存读取还快，线程增加几乎无收益，瓶颈是 **IO/内存带宽**；
- 生产环境若用 8–16 核 + NVMe，MD5/SHA-256 可到 4–8×；XXH64 仍主要受设备带宽限制。

### 2.3 备份文件级并行的实测

> 测量口径：当前单目标备份是串行实现；下表的"并行"是模拟"每文件一个任务、共享同一 `copy_file_with_checksum` + `verify_file`"的调度方式，用于评估并发收益。

**大文件**：16 个 8 MB（128 MB），单目标，包含拷贝后校验。

| 方式 | 耗时 | 吞吐 | 相对串行 |
|---|---|---|---|
| 现状串行 | 0.949 s | 135 MB/s | 1.00× |
| 4 文件并行 | 0.342 s | 374 MB/s | **2.77×** |
| 8 文件并行 | 0.963 s | 133 MB/s | 0.99× |

**小文件**：300 个 128 KB（38 MB），单目标。

| 方式 | 耗时 | 吞吐 | 相对串行 |
|---|---|---|---|
| 现状串行 | 0.140 s | 267 MB/s | 1.00× |
| 4 文件并行 | 0.203 s | 185 MB/s | 0.69× |
| 8 文件并行 | 0.201 s | 187 MB/s | 0.70× |

结论：

- 并行拷贝对大文件有效，但 8 线程会因磁盘/页缓存竞争退化；
- 小文件的线程池与任务调度开销大于收益，应使用批处理或"合并小文件任务"；
- 并发度必须按**文件大小 + 设备类型**自适应，而不是固定值。

### 2.4 导入线程数的实测

400 个 256 KB 文件（100 MB），复制模式 + 计算校验和，运行中修改 `max_import_workers`：

| 线程数 | 耗时 | 吞吐 | 导入成功 |
|---|---|---|---|
| 4 | 0.612 s | 163 MB/s | 400 |
| 8 | 0.639 s | 157 MB/s | 400 |
| 16 | 0.614 s | 163 MB/s | 400 |

本机导入已经受磁盘写入/数据库/页缓存限制，单纯增加线程没有收益。真实存储卡场景下，哈希、EXIF、MediaInfo 与 IO 的交叠会更明显，但仍需配合流水线与批量入库，不能只调线程数。

### 2.5 "边拷边算"的实测反例

24 个 4 MB 文件（96 MB），MD5，冷读源文件：

| 方式 | 耗时 | 吞吐 |
|---|---|---|
| `shutil.copy2` + 对副本哈希（现状导入复制模式） | 0.304 s | 315 MB/s |
| `copy_file_with_checksum`（Python 读→哈希→写） | 0.909 s | 106 MB/s |

结论：**不要用 Python 循环替换内核拷贝**。`shutil.copy2` 在 Linux 走 `sendfile`、macOS 走 `fcopyfile`、Windows 走 `CopyFileEx`，内核路径远快于 Python `read/write`。若要做"单读多写 + 边拷边算"，必须用原生 C/Rust 管线、`pwritev` 大块写、预分配，或保留内核拷贝 + 并行哈希阶段；否则单次读盘省下的时间会被 Python 写路径吃掉。

---

## 3. 多核多线程目标设计

### 3.1 并行度解析

新增统一解析函数（建议放在 `App/__init__.py`）：

```python
def resolve_worker_count(configured, task_count, *, cap=32):
    if task_count <= 1:
        return 1
    if configured and configured > 0:
        workers = int(configured)
    else:
        workers = max(4, (os.cpu_count() or 4) * 2)
    return max(1, min(workers, task_count, cap))
```

配置语义：

- `max_import_workers=0`：按 CPU 自动（2×核数，至少 4，最多 32）；
- `max_verify_workers=0`：批量校验/备份校验/MHL 校验自动；
- `max_parallel_copies`：单目标内并行文件数（现在未被使用），按设备类型设上限；
- 保留正数配置以尊重用户显式设置。

### 3.2 导入模块

| 改造 | 说明 | 预期 |
|---|---|---|
| 自动线程数 | 用 `resolve_worker_count` 替换固定 4 | 多核/多卡场景不再人为封顶 |
| 元数据分离 | EXIF/MediaInfo 放独立低优先级池；哈希/复制不被慢元数据阻塞 | 大卡导入吞吐更平稳 |
| 流式分批 | 扫描/处理/入库按 2k 一批，避免全量驻留内存 | 崩溃损失小，内存有界 |
| 批量入库 | 2k 或 2 s 提交一次；shot 查询缓存；FTS 批量写 | 去掉逐行放大 |
| 复制策略 | 保留 `copy2` 内核拷贝 + 并行哈希；若做单读多写，需原生管线 | 避免 Python 写路径退化 |
| 校验复用 | 复制后哈希结果写入缓存，后续备份直接复用 | 避免重复哈希 |

### 3.3 批量校验模块

把 `verify_files_batch` 改为顺序保持的并行实现：

```python
def verify_files_batch(self, file_pairs, algorithm, progress_callback=None,
                       max_workers=None):
    total = len(file_pairs)
    workers = resolve_worker_count(
        config.max_verify_workers if max_workers is None else max_workers,
        total, cap=16,
    )
    results = [None] * total

    def work(source, target):
        # 每个任务独立读源/目标；异常转错误结果，不中断其他文件
        ...

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, s, t): i for i, (s, t) in enumerate(file_pairs)}
        for future in as_completed(futures):
            results[futures[future]] = future.result()
            # 进度只在调用线程回调，避免 UI 多线程竞争
    return results
```

要点：

- 结果按输入下标回填，保持顺序；
- 进度回调只在主调度线程触发；
- 单文件异常只影响自身；
- `max_workers=1` 时走串行路径，避免线程池开销；
- 生产环境需把 `_uncached_checksum` 的持久缓存写入改为**批量写/延迟写**，否则 SQLite 单写者会成为新瓶颈（当前每个文件 1 次 `_remember` 写事务）。

### 3.4 备份校验 / MHL 校验

- `verify_backup`：把 `(asset, backup_location)` 展开成任务，线程池并行；统计用锁保护，进度按任务数 10 Hz 聚合；
- `verify_against_mhl`：解析清单一次，`root.resolve()` 只做一次；路径校验在主线程完成，哈希任务并行；`details` 按原顺序回填；
- 取消：主线程设置取消标志，`shutdown(cancel_futures=True)`，运行中的任务在块边界退出；
- 未知算法仍跳过，不静默当作通过。

### 3.5 备份模块

1. **单目标文件级并行**：每目标一个调度器，内部 `ThreadPoolExecutor(max_workers=min(max_parallel_copies, 文件数))`；完成计数、失败列表、pending 集合在锁内更新。
2. **消除 pending O(N²)**：当前 `if relative in target.pending_files: target.pending_files.remove(relative)` 是 O(N)，40 万文件会退化为 O(N²)。改为 `pending_set`，结束时一次性生成列表。
3. **持久化节流**：`persist_callback` 从"每文件"改为"每 1 s 或每 200 个文件"，最终再强制保存一次。
4. **并发度分级**：
   - NVMe：4–8；
   - SATA SSD：2–4；
   - HDD：1–2（必须顺序）；
   - 网络：4–16（受单连接窗口限制）；
   - 小文件（< 1 MB）：批处理，不直接并行。
5. **单读多写**：源读一次、哈希一次、广播到各目标写队列；慢目标背压；若源带宽充足且目标数多，可切换"独立读"模式。该模式建议在原生管线中实现。
6. **校验分级**：L1 边拷边算；L2 冷读复算延后到后台 scrub；避免写完立即整文件复读（页缓存不证明持久化）。

### 3.6 单文件分块多核校验

XXH64 是串行流式算法，**不能在保持摘要不变的前提下分块并行**。若要在单文件内用满多核，需引入新算法与 manifest 版本：

```
文件 → 8 MiB 块 × N
      → 每块独立哈希（线程池并行）
      → 两两合并成 Merkle 根（确定性，与线程数无关）
      → 根写入 manifest；块摘要可选存储
```

- 算法建议：XXH3-128（快、128 位）或 BLAKE3（可多核、密码学级）；
- 兼容：旧资产继续用 XXH64；MHL 默认仍输出 `xxh64`；
- 收益：单文件 4 GB 可从"单核"扩展到"多核"；支持断点续验、坏块定位、按块抽样；
- 代价：摘要格式变化，必须版本化并与交付方确认。

### 3.7 数据库与 UI

- 单写线程 + 批量提交（500–2000 条）；
- `PRAGMA cache_size=-262144`、`mmap_size`、`temp_store=MEMORY`、`wal_autocheckpoint`；
- FTS 批量写入/一次性重建；shot 查询进程内缓存；
- 校验缓存：命中不写 `accessed_at`；PUT 批量、定时回写；
- UI：进度 10 Hz 聚合、日志环形缓冲（5000 行）、表格批量刷新、缩略图池降优先级；
- 主线程不做任何哈希、序列化、DB 操作。

---

## 4. 正确性与安全性设计

### 4.1 不改变既有语义

- XXH64/MD5 摘要算法与十六进制输出保持不变；
- 并行只改变执行方式，不改变结果：顺序保持、逐文件隔离、取消可中断；
- 备份的 `failed_files`、`pending_files`、`completed_files`、`verified` 语义保持；
- 现有 553 项云端测试作为回归门禁。

### 4.2 并行下的线程安全

| 共享状态 | 方案 |
|---|---|
| `target.completed_files/copied_bytes` | 锁内自增 |
| `failed_files` / `pending_set` | 锁内更新；结束时一次性转列表 |
| `ChecksumService._cache` | 已有锁；保持 |
| SQLite | 每线程连接；单写线程批量提交 |
| UI 回调 | 只在调度线程触发，10 Hz 聚合 |
| 取消 | 原子标志 + 块边界检查 |

### 4.3 校验准确性

- 验证路径继续绕过缓存，读取真实内容；
- 缓存键增加 `ino` 与 `ctime_ns`，避免同大小同 mtime 的内容替换命中过期哈希；
- 写完必须 `fdatasync`（组提交）后才标记"已持久化"；
- 完整性等级：L0 大小 → L1 边拷边算（128 位）→ L2 冷读/后台 scrub → L3 交付 SHA-256 → L4 周期巡检；
- 故障注入：位翻转、截断、零填充、同名替换、kill -9、网络中断、磁盘写满。

### 4.4 并行度与资源上限

- 线程总数上限：`min(CPU×2, 32)`；备份另受设备队列限制；
- 内存：每线程 4 MB 缓冲，16 线程约 64 MB；若改大缓冲需同步调整上限；
- HDD 检测 `rotational`，自动降到 1–2 流；
- 网络目标按带宽/延迟探测，避免"越并越慢"。

---

## 5. 实施路线（按依赖排序）

| 阶段 | 内容 | 预期收益 | 风险 |
|---|---|---|---|
| **P0 止血** | 备份 journal 替代全量快照；UI 10 Hz；校验缓存批量；pending 集合化 | 10 万文件从小时级降到分钟级 | 低 |
| **P1 并行校验/备份** | `verify_files_batch`、`verify_backup`、MHL 并行；单目标文件级并行 + 设备分级；导入自动线程 | MD5/SHA-256 2–8×；大文件备份 2–4× | 中 |
| **P2 数据面** | 单读多写扇出、原生缓冲管线、预分配、fsync 组提交、校验分级 | 吃满 NVMe/100GbE；减少读写遍数 | 中高 |
| **P3 单文件多核** | 分块 Merkle + XXH3-128/BLAKE3 + manifest 版本 | 单大文件 2–8×；可定位坏块 | 中高（格式变更） |
| **P4 规模化** | 流式扫描、DB 单写线程、FTS 批量、元数据进程池 | 百万文件内存/DB 可控 | 中 |

> 不建议先做 GPU：哈希受 PCIe/内存带宽限制；仅在数据已在显存、视频/RAW 解码、色彩变换、纠删码等场景有价值。OpenGL 在 macOS 最高 4.1、无 compute shader；Vulkan 需 MoltenVK，优先 Metal/D3D12/Vulkan 抽象 + CPU 回退。

---

## 6. 生产环境基准与验收

### 6.1 必测矩阵

| 维度 | 取值 |
|---|---|
| 文件大小 | 4 KB / 1 MB / 10 MB / 100 MB / 4 GB |
| 文件数 | 1k / 10k / 100k / 1M |
| 算法 | XXH64 / MD5 / SHA-256 / XXH3-128 |
| 源 | NVMe / USB 读卡器 / SMB / NFS |
| 目标 | 单 NVMe / 双 NVMe / 4×RAID0 / 100GbE |
| 并发 | 1 / 2 / 4 / 8 / 16 / 32 |
| 校验级别 | L0 / L1 / L2a / L2b / L3 |

### 6.2 指标

- 端到端吞吐（GB/s）、文件速率（files/s）；
- 有效带宽利用率 = 实际吞吐 / min(源带宽, Σ目标带宽)；
- CPU 利用率、每核占用、GIL 等待（py-spy）；
- IO：`iostat -x` 的 `await`、`aqu-sz`、`%util`；
- 数据库：提交次数/s、WAL 增长、事务 p99；
- UI：事件循环 p99 滞后、日志行数、内存；
- 校验：覆盖率、误报/漏报、恢复点。

### 6.3 验收标准（建议）

| 项 | 目标 |
|---|---|
| 数据面 | 吞吐 ≥ 85% × min(源带宽, Σ目标带宽) |
| 校验并行 | MD5/SHA-256 在 8 核上 ≥ 4×；XXH64 不退化 |
| 备份并行 | 大文件 4 线程 ≥ 2×；小文件不退化为负收益 |
| 快照 | 10 万文件序列化 ≤ 分钟级；无 O(N²) |
| UI | 事件循环 p99 < 50 ms |
| 崩溃恢复 | kill -9 损失 ≤ 1 文件或 ≤ 2 s/目标 |
| 校验准确性 | 注入故障检出 100%，误报 0 |
| 兼容性 | 现有测试全绿；MHL 读写不回归 |

---

## 7. 风险与边界

1. **物理上限**：单盘、单读卡器、单条网络无法被线程突破；线程只解决 CPU/等待重叠。
2. **XXH64 已足够快**：默认算法下加线程收益很小；需要并行时应优先考虑 IO 并发、设备并行、分块新算法。
3. **小文件反效果**：线程池与任务调度开销可能大于收益；需批处理。
4. **HDD 随机化**：多流会让磁头寻道，吞吐可能下降数倍；必须设备感知。
5. **SQLite 单写者**：并行哈希会把压力转移到缓存写入；必须批量/单写线程，否则新瓶颈。
6. **UI 信号洪泛**：每 4 MB/每文件回调会在高吞吐下压垮主线程；必须聚合。
7. **Python 写路径**：不要用 Python 循环替换 `copy2`；单读多写需要原生实现。
8. **摘要兼容**：分块 Merkle 会改变摘要；必须版本化，旧资产不重算。
9. **fsync 成本**：逐文件 `F_FULLFSYNC` 会严重降速；必须组提交。
10. **过度并行**：备份 8 线程在本机已退化；默认 4 并做上限保护。

---

## 8. 建议的代码改动清单（未落库，供实施）

| 文件 | 改动 |
|---|---|
| `App/__init__.py` | 新增 `resolve_worker_count`；`max_import_workers=0`、`max_verify_workers=0`；使用 `max_parallel_copies` |
| `Utils/common.py` | 允许并行度配置为 0（自动） |
| `Services/checksum_service.py` | `verify_files_batch` 并行、顺序保持、进度主线程回调；缓存批量写 |
| `Services/media_import_service.py` | 自动线程数；复制模式复用哈希；分批入库 |
| `Services/backup_service.py` | 单目标文件级并行；pending 集合；持久化节流；设备分级 |
| `Services/backup_service.py` | `verify_backup` 并行；进度聚合 |
| `Services/mhl_service.py` | 并行校验；根目录只 resolve 一次 |
| `Services/repositories/backup_job_repository.py` | 追加式 journal + 汇总行 |
| `Services/repositories/checksum_cache_repository.py` | 去命中 UPDATE；批量 PUT |
| `Services/repositories/asset_repository.py` | shot 缓存；FTS 批量 |
| `Views/backup_view.py` / `Views/media_import_view.py` | 10 Hz 进度；日志环形缓冲 |
| `Utils/scanner.py` | DirEntry 一次 stat；流式批量 |
| `build/benchmark_parallel.py` | 新增并行基准工具（建议） |

### 8.1 备份 journal 建议

```sql
CREATE TABLE backup_file_progress (
    job_id      TEXT NOT NULL,
    target_path TEXT NOT NULL,
    relative    TEXT NOT NULL,
    size        INTEGER NOT NULL,
    mtime_ns    INTEGER,
    checksum    TEXT,
    status      TEXT NOT NULL,
    error       TEXT,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (job_id, target_path, relative)
) WITHOUT ROWID;
CREATE INDEX idx_bfp_job_status ON backup_file_progress(job_id, status);
```

每 1 s 或 1000 条批量 upsert；作业汇总行 1 Hz 更新；完成时只写一次最终 manifest。

### 8.2 基准复现

本报告数据由独立脚本生成（未写入仓库），核心命令形态：

```bash
# 校验哈希扩展：64×8MB，1/2/4/8 线程，MD5 与 XXH64
python3 /tmp/bench_hash_focus.py

# 导入线程数、备份并行、复制两遍/一遍、快照放大
python3 /tmp/bench_dit_parallel.py
```

---

## 9. 结论

- **CPU 多线程值得做，但要分层**：CPU 受限的 MD5/SHA-256 可线性扩展；默认 XXH64 更受 IO/内存限制，收益有限。
- **导入模块的瓶颈不是线程数**，而是固定 4 线程、逐文件 DB 放大、UI 洪泛和全量快照；先解决这些，线程才有意义。
- **备份模块应做"设备感知的文件级并行 + 并发上限 + 小文件批处理"**，而不是固定线程数；本机大文件 4 线程 2.77×，小文件并行反而变慢。
- **单文件多核需要新算法**（分块 Merkle/XXH3-128/BLAKE3），XXH64 摘要无法在保持兼容的前提下并行。
- **百倍吞吐来自消除 O(N²)、减少读写遍数、填满设备队列和必要时的硬件并行**；线程是必要但不充分条件。
