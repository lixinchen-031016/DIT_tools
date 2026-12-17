# DIT 工作站 Python + C 跨平台加速与多核优化完整报告

> 分析对象：`https://github.com/lixinchen-031016/DIT_tools`
> 代码版本：`81e360cf0fb4fd0d9355758647efab0713e5fd10`（2026-12-16）
> 报告环境：Linux 5.15，2 vCPU，Python 3.14.8，xxhash 3.6.0，虚拟磁盘
> 报告性质：静态代码分析 + 独立基准测量 + 可落地改造方案
> 说明：本轮只输出报告，未修改代码库；文中的"建议实现"均未落库
> 配套报告：《DIT 工作站多核多线程导入校验优化报告》——本报告在其基础上，重点补齐 Python + C 原生加速、跨平台交付与 PyPI 选型

---

## 0. 执行摘要

### 0.1 六条结论

1. **优先用成熟 PyPI 包，不要为哈希自己写 C**。`xxhash`、`blake3`、`orjson` 等已有跨平台 wheel，性能和维护成本都优于自研扩展。
2. **真正值得写 C/Rust 的是数据面**：一次读源、哈希、扇出写多目标、组提交 `fsync`。实测 Python 循环"边拷边算"只有 106 MB/s，而 `shutil.copy2` + 哈希副本可达 315 MB/s，说明 Python 写路径才是瓶颈。
3. **多线程有效，但要按算法区分**。MD5 在 2 vCPU 上 1→8 线程为 1.46×；默认 XXH64 只有 1.07×，因为它已受 IO/内存带宽限制。生产 8–16 核上 MD5/SHA-256 可到 4–8×，XXH64 仍主要受设备限制。
4. **比加线程更大的收益是消除串行放大**。备份每完成 1 个文件就全量重写快照，实测 1200 文件 7.13 s，外推 10 万文件 13.8 h、40 万文件 220.2 h；这是 TB 级作业的第一瓶颈。
5. **并行备份有阈值**。16×8 MB 大文件 4 线程为 2.77×；300×128 KB 小文件并行反而降到 0.69×。必须做设备感知、文件大小分级和并发上限。
6. **跨平台的关键不是"写 C"，而是"稳定 ABI + 平台后端隔离 + cibuildwheel 矩阵 + 纯 Python 回退 + 签名/公证"**。自己写扩展时优先 `abi3`、Rust PyO3 或独立 helper 进程。

### 0.2 收益预期（按本机实测校准）

| 模块 | 现状 | 目标方案 | 本机实测/推算 | 生产预期 |
|---|---|---|---|---|
| 批量校验（MD5/SHA-256） | 单线程 | 并行 + 缓存批量 | 2 核 1.46× | 8–16 核 4–8× |
| 批量校验（XXH64） | 单线程 | 并行 + IO 并发 | 1.07× | 1–2×，受设备限制 |
| 备份（大文件单目标） | 文件串行 | 设备感知文件级并行 | 4 线程 2.77× | 2–4× |
| 备份（小文件单目标） | 文件串行 | 小文件批处理 | 并行 0.69×（更慢） | 需批处理，不宜直接并行 |
| 导入（400×256 KB） | 4 线程 | 自动线程 + 批量入库 | 8/16 线程 ≈1× | 需流水线，线程不是唯一解 |
| 快照持久化 | 每文件全量 JSON | 追加 journal + 批量 | 1200 文件 7.13 s | 10 万文件从小时级降到分钟级 |
| 单文件大素材 | 单线程哈希 | 分块 Merkle + 多核 | 受核数限制 | 新算法下 2–8×；XXH64 不可并行 |

> 百倍吞吐来自"消除 O(N²) + 减少读写遍数 + 填满设备队列 + 必要硬件并行"的叠加；线程和 C 扩展只是放大器，不是根因。

---

## 1. 范围、方法与基线

### 1.1 分析范围

- 导入：`Services/media_import_service.py`
- 校验：`Services/checksum_service.py`
- 备份：`Services/backup_service.py`、`Services/repositories/backup_job_repository.py`
- 校验缓存：`Services/repositories/checksum_cache_repository.py`
- MHL：`Services/mhl_service.py`
- 扫描：`Utils/scanner.py`
- 数据库：`Services/repositories/asset_repository.py`
- UI：`Views/backup_view.py`、`Views/media_import_view.py`
- 配置：`App/__init__.py`、`Utils/common.py`

### 1.2 方法

1. 静态链路分析：从 UI → Service → Repository → SQLite。
2. 独立基准：不修改仓库，使用仓库现有类与函数在临时目录测量。
3. 关键指标：墙钟、吞吐（MB/s）、相对加速、H 小时外推。
4. 环境局限：2 vCPU、虚拟盘、页缓存、无 `fsync`，数据只用于**相对比较**；生产必须在目标硬件重测。

### 1.3 基线配置

| 配置 | 当前值 | 问题 |
|---|---|---|
| `max_import_workers` | 4 | 固定值，多核/多卡吃不满 |
| `checksum_buffer_size` | 4 MB | 可接受；线程多时注意内存 |
| `max_parallel_copies` | 4 | **代码中未使用** |
| `verify_after_copy` | True | 写完立即整文件复读 |
| 默认算法 | XXH64 | 64 位；单文件不可分块并行 |
| 备份快照 | 每文件全量 | O(N²) 写放大 |

---

## 2. 现状与瓶颈

### 2.1 导入链路

```
扫描（单线程 scandir，全部 Path 排序）
  → ThreadPool(4)
      每文件：stat → 哈希（读源 1 次）
                    → EXIF/MediaInfo
                    → [复制模式] shutil.copy2（读源 + 写目标）
                    → [复制模式] 对目标副本再哈希（读目标 1 次）
  → 全部完成后一次性 add_media_assets_batch()
      每行 shot 查询 + 每行 FTS 删除/插入
  → 写审计日志
```

问题：

- 固定 4 线程，哈希/元数据/复制互相争抢；
- 复制模式多一次目标读；
- 全部完成后才入库，内存高、崩溃丢整批；
- 逐行 shot 查询与 FTS 写放大；
- 每文件日志行，UI 洪泛。

### 2.2 校验链路

```
compute_file_checksum(path)
  → stat
  → 内存 LRU 查
  → SQLite checksum_cache 查（命中还 UPDATE accessed_at）
  → 未命中：4 MB 循环读 + hash
  → 写 SQLite 缓存
```

问题：

- 验证路径虽绕过缓存，但写缓存仍每文件一次事务；
- `verify_files_batch` 单线程；
- 无分块 Merkle，单文件无法多核；
- 缓存键只有 path+size+mtime，`touch -r` 可命中过期值；
- 写完不 `fsync` 即标记成功。

### 2.3 备份链路

```
scan_source（再次 stat）
  → ThreadPool(max_workers=目标数)
      每目标线程内逐文件串行：
        目标存在且大小一致 → 读源哈希 + 复读目标哈希 → 跳过
        否则 copy_file_with_checksum（读源 + 写目标 + 哈希）
             → verify_file（整文件复读目标）
             → 每完成 1 个文件 save_backup_job()
                  → json.dumps(整个文件清单) + INSERT OR REPLACE
  → 可选复读源卡
  → finalize 再保存一次
```

问题：

- 单目标内文件串行，无法填满 NVMe 队列；
- 每个目标独立读源，双目标源读 2 次；
- 每文件全量快照，O(N²)；
- `pending_files` 用 list `remove`，O(N²)；
- 写完立即整文件复读，页缓存不代表落盘；
- 每 4 MB/每文件 UI 回调。

### 2.4 瓶颈清单

| 编号 | 瓶颈 | 代码位置 | 机制 | 影响 |
|---|---|---|---|---|
| B1 | 快照 O(N²) | `backup_service.py:935-936, 973-977`；`backup_job_repository.py:14-54` | 每文件序列化全量文件清单并整行重写 | 40 万文件约 220 h |
| B2 | 单目标单流 | `backup_service.py:438-456, 809-970` | 目标内文件串行 | 无法填满设备队列 |
| B3 | 每文件 2 次写事务 | `checksum_cache_repository.py:24-44, 65-81` | 命中也 UPDATE；写入独立事务 | 40 万文件约 80 万次提交 |
| B4 | 拷贝后整文件复读 | `backup_service.py:915-929` | 写完立即全文 `verify_file` | 额外 1 遍目标读 |
| B5 | 每目标重读源 | `backup_service.py:899` | 目标线程独立读源 | 双目标源读 2 次 |
| B6 | UI 洪泛 | `checksum_service.py:246-247`；`backup_view.py:1211-1217` | 每 4 MB 信号；每文件日志 | 主线程 p99 恶化 |
| B7 | 导入固定 4 线程 | `App/__init__.py:282`；`media_import_service.py:295` | 线程数硬编码 | 多核吃不满 |
| B8 | 逐行 DB 放大 | `asset_repository.py:117-139` | 每行 shot 查询 + FTS 删/插 | 大文件数下额外数分钟 |
| B9 | 扫描多次 stat | `scanner.py:46-71, 105-107`；`backup_service.py:74-84` | `is_file()` 再 stat；扫描后再 stat | 百万文件元数据面 |
| B10 | 独立校验串行 | `backup_service.py:286-326`；`mhl_service.py:233-260` | 逐文件复读、逐条 resolve | 校验长尾 |
| B11 | 64 位默认 + 缓存键 | `checksum_service.py:51-54, 208-220` | XXH64；键只有 path+size+mtime | 碰撞概率；`touch -r` 命中过期 |
| B12 | 无持久化语义 | `checksum_service.py:287-298` | 写完不 fsync 即标记成功 | 掉电丢尾 |

### 2.5 实测数据

#### 2.5.1 哈希多线程扩展

**方法**：64×8 MB，源/目标硬链接，每对哈希一次，总读 1 GB；页缓存预热；3 次取中位数。当前 `verify_files_batch` 是串行，表为"同一服务、每对文件一个任务"的并行模拟。

| 线程 | MD5 耗时 | MD5 吞吐 | MD5 加速 | XXH64 耗时 | XXH64 吞吐 | XXH64 加速 |
|---|---|---|---|---|---|---|
| 1 | 2.152 s | 476 MB/s | 1.00× | 0.422 s | 2,428 MB/s | 1.00× |
| 2 | 1.605 s | 638 MB/s | 1.34× | 0.440 s | 2,327 MB/s | 0.96× |
| 4 | 1.555 s | 659 MB/s | 1.38× | 0.430 s | 2,379 MB/s | 0.98× |
| 8 | 1.470 s | 696 MB/s | 1.46× | 0.393 s | 2,607 MB/s | 1.07× |

解释：

- MD5/SHA-256 是 CPU 受限，多线程有效；2 核 1.46× 已接近上限；
- XXH64 单核 2.4 GB/s，已快于页缓存读取，线程增加几乎无收益；
- 生产 8–16 核 + NVMe 才能看到 4–8×（MD5/SHA-256）。

#### 2.5.2 备份文件级并行

**大文件**：16×8 MB（128 MB），单目标，含拷贝后校验。当前为串行；"并行"为每文件一个任务的模拟。

| 方式 | 耗时 | 吞吐 | 相对串行 |
|---|---|---|---|
| 现状串行 | 0.949 s | 135 MB/s | 1.00× |
| 4 文件并行 | 0.342 s | 374 MB/s | 2.77× |
| 8 文件并行 | 0.963 s | 133 MB/s | 0.99× |

**小文件**：300×128 KB（38 MB）。

| 方式 | 耗时 | 吞吐 | 相对串行 |
|---|---|---|---|
| 现状串行 | 0.140 s | 267 MB/s | 1.00× |
| 4 文件并行 | 0.203 s | 185 MB/s | 0.69× |
| 8 文件并行 | 0.201 s | 187 MB/s | 0.70× |

结论：大文件 4 线程有效，8 线程退化；小文件并行是负收益，应批处理。

#### 2.5.3 导入线程数

400×256 KB（100 MB），复制 + 计算校验和，运行中修改 `max_import_workers`：

| 线程 | 耗时 | 吞吐 | 成功 |
|---|---|---|---|
| 4 | 0.612 s | 163 MB/s | 400 |
| 8 | 0.639 s | 157 MB/s | 400 |
| 16 | 0.614 s | 163 MB/s | 400 |

本机导入受磁盘写入/DB/页缓存限制，单加线程无收益；真实卡场景需配合流水线与批量入库。

#### 2.5.4 "边拷边算"反例

24×4 MB（96 MB），MD5，冷读源：

| 方式 | 耗时 | 吞吐 |
|---|---|---|
| `shutil.copy2` + 对副本哈希（现状复制模式） | 0.304 s | 315 MB/s |
| `copy_file_with_checksum`（Python 读→哈希→写） | 0.909 s | 106 MB/s |

结论：不要用 Python 循环替换内核拷贝。要做单读多写，必须用原生 C/Rust 管线或保留 `copy2` + 并行哈希阶段。

#### 2.5.5 快照 O(N²)

使用真实 `BackupJobRepository.save()`，1200 文件，每完成 1 个文件保存一次：

| 文件数 | 实测 | 外推 10 万 | 外推 40 万 |
|---|---|---|---|
| 1,200 | 7.13 s | 13.8 h | 220.2 h |

外推只含 JSON 序列化 + SQLite 写入，不含文件拷贝。

---

## 3. 目标架构

### 3.1 分层

```
┌──────────────────────────────────────────────┐
│ PySide6 UI                                   │
│ - 10 Hz 聚合进度；日志环形缓冲；取消按钮       │
└───────────────┬──────────────────────────────┘
                │ Qt 信号（主线程）
┌───────────────▼──────────────────────────────┐
│ Application Services                         │
│ - 导入编排、校验编排、备份编排、取消/暂停       │
│ - 线程池、背压、重试、统计                      │
└───────┬───────────────┬──────────────────────┘
        │               │
┌───────▼──────┐  ┌─────▼──────────────────────┐
│ Python 快路径 │  │ 原生数据面（可选）           │
│ os.scandir   │  │ C/Rust: copy+hash+fanout    │
│ shutil.copy2 │  │ Linux/macOS/Windows 后端    │
│ xxhash/blake3│  │ GIL 释放；原子取消；预分配   │
│ orjson       │  │ 失败自动回退 Python         │
└───────┬──────┘  └─────┬──────────────────────┘
        │               │
┌───────▼───────────────▼──────────────────────┐
│ SQLite（单写线程、批量提交、WAL）              │
│ - 资产、备份进度 journal、校验缓存             │
└──────────────────────────────────────────────┘
```

### 3.2 线程/进程拓扑

| 池 | 默认大小 | 任务 | 背压 |
|---|---|---|---|
| 导入池 | `min(2×CPU, 32)` | stat、哈希、复制 | 有界队列 |
| 元数据池 | `min(CPU, 8)` | EXIF/MediaInfo | 低优先级，可丢弃 |
| 校验池 | `min(2×CPU, 16)` | 文件对/资产校验 | 有界 |
| 备份目标池 | 设备感知 1–8 | 文件拷贝 | 每目标有界 |
| DB 写线程 | 1 | 批量 insert/upsert | 队列 |
| UI 主线程 | 1 | 聚合进度 | 合并/丢弃 |

统一解析：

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

- `max_import_workers=0`：自动，2×核数，至少 4，最多 32；
- `max_verify_workers=0`：批量/备份/MHL 校验自动；
- `max_parallel_copies`：单目标文件级并行数，按设备类型设上限；
- 正数：尊重用户显式配置。

### 3.3 数据面设计

#### 3.3.1 两种复制路径

| 路径 | 适用 | 实现 | 优缺点 |
|---|---|---|---|
| 内核拷贝 + 并行哈希 | 单目标、普通导入 | `copy2` → 哈希目标 | 内核快；多一遍目标读 |
| 原生单读多写 | 多目标备份、TB 级 | C/Rust `preadv` + `pwritev` + hash + fanout | 源读一次；需原生实现 |

不建议：Python 循环 `read→hash→write` 替换 `copy2`（实测 315→106 MB/s）。

#### 3.3.2 单读多写

```
源读线程（1）
  → 块队列（有界，8–32 MB/块）
      → 哈希线程（1–N，按算法）
      → 每目标写线程（1–2，设备感知）
      → 每目标 fsync 组提交
```

- 慢目标背压到块队列，防止内存膨胀；
- 目标数多且源带宽充足时，可切换"每目标独立读"；
- 预分配 `posix_fallocate`/`F_PREALLOCATE`/`SetEndOfFile`；
- 组提交：每 1 s 或 64 MB `fdatasync`/`F_FULLFSYNC`/`FlushFileBuffers`；
- 失败只影响该目标，其他目标继续；重试从 journal 恢复。

#### 3.3.3 校验位置

- L1：拷贝时对源块哈希（不额外读目标）；
- 目标写完后可选冷读抽样；
- 不在拷贝后立即整文件复读（页缓存不证明持久化）；
- 完整校验交给后台 scrub 或交付前 L3。

### 3.4 哈希策略

| 场景 | 算法 | 说明 |
|---|---|---|
| 现有资产兼容 | XXH64 | 不改摘要，MHL 默认 |
| 新资产默认 | XXH3-128 | 128 位，快，降低碰撞 |
| 交付级 | SHA-256 | 与客户/发行方约定 |
| 单文件多核 | XXH3-128/BLAKE3 + 分块 Merkle | 与线程数无关的根 |
| 块级校验 | CRC32C/XXH3 | 坏块定位 |

分块 Merkle：

```
文件 → 8 MiB 块 × N
      → 每块独立哈希（线程池）
      → 两两合并 → Merkle 根
      → 根写入 manifest（版本化）
```

- 兼容：旧资产不重算；新资产写 `algorithm_version`；
- 收益：单文件多核、断点续验、坏块定位、按块抽样；
- 代价：摘要格式变化，必须与交付方确认。

### 3.5 校验准确性分级

| 级别 | 内容 | 用途 |
|---|---|---|
| L0 | 大小 + 存在性 | 快速扫描 |
| L1 | 边拷边算 128 位 | 日常备份 |
| L2a | 冷读复算 | 后台 scrub |
| L2b | 定期巡检 | 长期归档 |
| L3 | SHA-256 全量 | 交付 |
| L4 | 抽样 + 坏块定位 | 大容量低成本 |

配套：

- 缓存键增加 `ino`、`ctime_ns`；
- 写完 `fdatasync` 后才标记持久化；
- 故障注入：位翻转、截断、零填充、同名替换、kill -9、网络中断、磁盘写满。

### 3.6 数据库与 UI

- 单写线程 + 批量提交（500–2000 条）；
- `PRAGMA cache_size=-262144`、`mmap_size`、`temp_store=MEMORY`、`wal_autocheckpoint`；
- FTS 批量写/一次性重建；shot 查询缓存；
- 校验缓存：命中不写 `accessed_at`；PUT 批量；
- UI：10 Hz 聚合、日志环形缓冲、表格批量刷新、缩略图低优先级；
- 主线程不做哈希、序列化、DB 操作。

---

## 4. 跨平台适配方案

### 4.1 平台能力矩阵

| 能力 | Linux | macOS | Windows |
|---|---|---|---|
| 内核拷贝 | `sendfile`/`copy_file_range` | `fcopyfile`/`clonefile` | `CopyFileEx`/ReFS 克隆 |
| 预分配 | `posix_fallocate` | `fcntl(F_PREALLOCATE)` | `SetEndOfFile`/`SetFileValidData` |
| 持久化 | `fdatasync` | `fcntl(F_FULLFSYNC)` | `FlushFileBuffers` |
| 路径 | UTF-8 bytes | NFD/NFC 差异 | UTF-16、长路径 |
| wheel | manylinux2014 | universal2/arm64 | win_amd64 |
| 签名 | 无 | codesign + 公证 | Authenticode |

### 4.2 原生实现方式对比

| 方式 | 适合 | 跨平台成本 | 建议 |
|---|---|---|---|
| 现成 PyPI 包 | 哈希、JSON、图像、视频 | 最低 | **首选** |
| C + 稳定 ABI | 小而热的循环、系统调用 | 中 | 用 `Py_LIMITED_API` |
| Cython | 包装 C 库 | 中 | 注意按版本出 wheel |
| pybind11 | C++ 集成 | 中高 | 不支持完整 abi3 |
| nanobind | C++ + abi3 | 中 | C++ 优先 |
| cffi/ctypes + 动态库 | 平台 API、可选加速 | 低-中 | 必须带回退 |
| Rust + PyO3 | 新数据面、并发、内存安全 | 中 | **原生数据面首选** |
| 独立 helper 进程 | GPU、驱动、易崩溃代码 | 低 | 崩溃隔离 |

### 4.3 稳定 ABI 与构建

- C：`Py_LIMITED_API=0x030B0000`（Python 3.11+），一个平台一个 wheel；
- Rust：PyO3 `abi3-py311` + `maturin`；
- C++：`nanobind` + abi3；
- Cython：显式开启 limited API，否则按 Python 版本出包；
- 不要 `-march=native`；运行时检测 AVX2/AVX-512/NEON；
- 构建矩阵：
  - Linux：`manylinux2014_x86_64`、`manylinux2014_aarch64`；
  - macOS：`x86_64`、`arm64`、`universal2`，部署目标 ≥ 11.0；
  - Windows：`win_amd64`，必要时 `win_arm64`；
- 工具：`cibuildwheel`、`auditwheel`、`delocate`、`delvewheel`、`maturin`、`scikit-build-core`。

### 4.4 打包与签名

- PyInstaller spec 收集 `.so/.pyd/.dll/.dylib`；
- macOS：逐个 dylib 签名，Hardened Runtime，公证；避免 `--deep`；
- Windows：VC Runtime、DLL 搜索路径、长路径、杀软误报；
- Linux：glibc 兼容（manylinux2014）；
- 目标机器不需要编译器；
- 提供纯 Python 回退和 `enable_native_io` 开关。

### 4.5 测试矩阵

| 维度 | 取值 |
|---|---|
| OS | Ubuntu 22.04、macOS 13/14（arm64）、Windows 2022 |
| Python | 3.11、3.12、3.13、3.14 |
| ABI | abi3 / 各版本 |
| 文件系统 | ext4、APFS、NTFS、SMB/NFS |
| 路径 | 非 ASCII、长路径、NFC/NFD、大小写不敏感 |
| 故障 | 取消、磁盘满、权限拒绝、文件被占用、kill -9 |
| 工具 | ASan/UBSan、TSan、fuzz、`abi3audit` |

---

## 5. PyPI 加速包选型

### 5.1 选型原则

1. 有 Windows/macOS/Linux 预编译 wheel；
2. 许可证兼容商业闭源分发；
3. 大块操作释放 GIL；
4. 维护活跃、包体可接受；
5. 有纯 Python 回退或可替换；
6. 先基准，后引入。

### 5.2 推荐清单

| 类别 | 包 | 用途 | 许可证（以官方为准） | 优先级 |
|---|---|---|---|---|
| 哈希 | `xxhash`（已在用） | XXH64/XXH3，C/SIMD | BSD-2 | P0 |
| 哈希 | `blake3` | 多核树式哈希 | CC0/Apache-2.0 | P1 |
| 哈希 | `google-crc32c` | 硬件 CRC32C | Apache-2.0 | P2 |
| JSON | `orjson` | journal/manifest 序列化 | Apache-2.0/MIT | P0 |
| 序列化 | `msgspec` | 结构化记录 | BSD-3 | P2 |
| 系统 | `psutil` | 设备/IO/CPU 画像 | BSD-3 | P1 |
| 图像 | `Pillow`（已在用） | 解码/缩放 | HPND | P0 |
| 图像 | `Pillow-SIMD` | SIMD 加速 | HPND | P2（需基准） |
| 图像 | `pyvips` | 批量缩略图/转码 | MIT；libvips LGPL-2.1 | P2 |
| 图像 | `opencv-python-headless` | SIMD 图像处理 | Apache-2.0；FFmpeg 需确认 | P3 |
| RAW/视频 | `rawpy`、`av`、`pymediainfo` | 已在用 | 见各自 LICENSE | 保持 |
| 元数据 | `pyexiv2`/`exiftool` | EXIF 读写 | **GPL，商业闭源慎用** | 需法务 |
| 数据库 | `apsw` | 更细 SQLite 控制 | 以官方为准 | P2 |
| 压缩 | `zstandard`、`lz4` | 清单/日志 | BSD | P2 |
| 构建 | `cibuildwheel`、`maturin`、`scikit-build-core` | 多平台 wheel | BSD/MIT/Apache | P0 |

### 5.3 不建议

- 为哈希自写 C：`xxhash`/`blake3` 已更快；
- `pyfastcopy`：维护弱，`shutil` 已用内核快拷；
- `pyopencl`：macOS 已弃用；
- `torch`/`cupy` 仅用于哈希：包体巨大、PCIe 受限；
- `Pillow-SIMD` 未基准就替换：可能与 Pillow 冲突；
- GPL 元数据库直接进闭源安装包：先法务评估。

### 5.4 包 vs 自研决策

| 需求 | 首选 |
|---|---|
| 哈希/JSON/图像解码 | 现成包 |
| 平台快速拷贝/预分配/fsync | cffi/ctypes 小封装 + 回退 |
| 单读多写 + 边拷边算 | Rust/PyO3 或独立 helper |
| GPU/驱动 | 独立进程，绝不进主进程 |

---

## 6. 模块改造清单

### 6.1 导入

| 改动 | 说明 |
|---|---|
| 自动线程数 | `resolve_worker_count` 替换固定 4 |
| 元数据分离 | EXIF/MediaInfo 独立低优先级池 |
| 流式分批 | 扫描/处理/入库按 2k 一批 |
| 批量入库 | 2k 或 2 s 提交；shot 缓存；FTS 批量 |
| 复制策略 | 保留 `copy2` + 并行哈希；单读多写走原生 |
| 校验复用 | 复制哈希写入缓存，备份直接复用 |

### 6.2 校验

- `verify_files_batch` 并行、顺序保持、进度主线程回调；
- 单文件异常只影响自身；
- `max_workers=1` 走串行；
- 缓存写入批量/延迟，避免 SQLite 单写者成为新瓶颈；
- 新增 XXH3-128/BLAKE3 + 分块 Merkle（版本化）；
- 缓存键增加 `ino`/`ctime_ns`。

### 6.3 备份

- 单目标文件级并行；`max_parallel_copies` 真正生效；
- `pending_set` 替代 list `remove`，消除 O(N²)；
- 持久化节流：每 1 s 或 200 文件；
- journal 追加式，完成时写最终 manifest；
- 设备分级：NVMe 4–8、SATA SSD 2–4、HDD 1–2、网络 4–16；
- 小文件批处理，不直接进线程池；
- 校验分级：L1 边拷边算，L2 后台 scrub；
- 单读多写：源读一次，哈希一次，广播到目标队列。

### 6.4 备份校验 / MHL

- `verify_backup` 按 `(asset, location)` 并行；统计加锁；进度 10 Hz；
- `verify_against_mhl` 根目录只 `resolve()` 一次；路径校验主线程；哈希并行；`details` 顺序回填；
- 未知算法仍跳过，不静默通过；
- 取消：原子标志 + `shutdown(cancel_futures=True)`。

### 6.5 扫描 / DB / UI

- `os.scandir` 直接取 `stat`，去掉多余 `is_file()`；
- 扫描结果带 `size/mtime_ns`，备份不再二次 stat；
- DB 单写线程 + 批量；FTS 批量；shot 缓存；
- UI 10 Hz 聚合；日志环形缓冲 5000 行；表格批量刷新；
- 缩略图池低优先级，避免与校验争 CPU。

### 6.6 配置

```python
max_import_workers: int = 0   # 0 = 自动
max_verify_workers: int = 0   # 0 = 自动
max_parallel_copies: int = 4  # 单目标并行文件数，按设备调整
enable_native_io: bool = True # 原生数据面开关
native_io_fallback: bool = True
checksum_buffer_size: int = 4 * 1024 * 1024
```

配置校验允许并行度为 0；设置文件写入时保留 0。

---

## 7. 原生数据面设计

### 7.1 API

```c
// dit_native.h
typedef struct {
    const char *src;
    const char *dst;
    const char *algo;      // "xxh64" | "xxh3-128" | "blake3"
    size_t chunk_size;     // 8–32 MiB
    int verify;            // 是否边写边算
} DitCopyRequest;

int dit_copy_hash(
    const DitCopyRequest *req,
    volatile int *cancel,
    char *hex_out, size_t hex_len,
    char *err, size_t err_len
);
```

要点：

- 包装层 `Py_BEGIN_ALLOW_THREADS` 释放 GIL；
- 取消用 `volatile int`/原子变量，块边界检查；
- 不在释放 GIL 时回调 Python；
- 错误码转异常；
- 目标失败只回滚该目标，不影响其他目标。

### 7.2 Python 包装与回退

```python
try:
    from DITWorkstation import _native
except ImportError:
    _native = None


def copy_file_with_checksum(src, dst, algorithm, cancel_check=None):
    if _native is not None and config.enable_native_io:
        try:
            return _native.copy_hash(src, dst, algorithm.value, cancel_check)
        except OSError:
            logger.warning("原生数据面失败，回退 Python", exc_info=True)
    return _python_copy_hash(src, dst, algorithm, cancel_check)
```

### 7.3 平台后端

| 平台 | 读/写 | 预分配 | 刷盘 | 克隆 |
|---|---|---|---|---|
| Linux | `preadv`/`pwritev` | `posix_fallocate` | `fdatasync` | `FICLONE` |
| macOS | `pread`/`pwrite` | `F_PREALLOCATE` | `F_FULLFSYNC` | `clonefile` |
| Windows | `ReadFile`/`WriteFile` + `OVERLAPPED` | `SetEndOfFile` | `FlushFileBuffers` | ReFS `FSCTL_DUPLICATE_EXTENTS_TO_FILE` |

### 7.4 何时启用原生

- 多目标备份、TB 级数据、单读多写；
- Python 数据面已证实是瓶颈（profile > 30% 墙钟）；
- 目标硬件稳定、可回归测试；
- 否则先用 Python + 现成包。

---

## 8. 性能模型与预期

### 8.1 模型

```
T = max(
    T_source_read,
    T_hash / H,              # H = 有效哈希并行度
    T_target_write,
    T_db,
    T_ui
)
```

Amdahl：

```
S = 1 / ((1 - p) + p / n)
```

- XXH64：`p` 很小（CPU 占比低），加线程收益有限；
- MD5/SHA-256：`p` 大，多核收益明显；
- 快照：从 O(N²) 降到 O(N)，规模越大收益越大；
- 单读多写：源读从 `N_targets` 次降到 1 次；
- 校验分级：减少全量复读。

### 8.2 场景预期

| 场景 | 主要瓶颈 | 优先手段 | 预期 |
|---|---|---|---|
| 10 万张照片导入 | 每文件开销、DB、UI | 并行 + 批量 + journal | 10–100× |
| 40 万文件备份 | 快照 O(N²)、单流 | journal + 并行 + 设备队列 | 10–100× |
| 4 TB 视频备份 | 目标写带宽 | 单读多写、原生管线 | 2–8× |
| 单 20 GB 大文件校验 | 单核哈希 | 分块 Merkle | 2–8× |
| 8–16 核 + NVMe | CPU 哈希 | 批量校验并行 | 4–8×（MD5/SHA） |
| 单盘/单卡 | 物理带宽 | 无解，只能吃满 85% | 1× |

### 8.3 百倍条件

1. 快照/DB 从 O(N²) 改为 O(N)；
2. 多目标并行/单读多写；
3. 设备队列填满；
4. 校验分级，避免重复全量读；
5. 目标盘聚合带宽足够（NVMe RAID/100GbE）。

单盘单文件不存在百倍空间，只能追求设备上限的 85%。

---

## 9. 实施路线

### P0：止血（不改校验语义）

- 备份 journal 替代全量快照；
- UI 10 Hz 聚合；
- 校验缓存批量写、命中不 UPDATE；
- `pending_set` 消除 O(N²)；
- 导入批量入库；
- 引入 `orjson`（可选）。

**退出标准**：10 万文件快照不再小时级；UI p99 < 50 ms；现有测试全绿。

### P1：并行校验与备份

- `verify_files_batch` 并行；
- `verify_backup`/MHL 并行；
- 单目标文件级并行 + 设备分级；
- 导入自动线程；
- `max_parallel_copies` 生效。

**退出标准**：MD5/SHA-256 8 核 ≥ 4×；大文件备份 4 线程 ≥ 2×；小文件不退化。

### P2：数据面

- 单读多写扇出；
- 原生 C/Rust 管线（可选）；
- 预分配、组提交 fsync；
- 校验分级；
- 扫描流式、DB 单写线程。

**退出标准**：吞吐 ≥ 85% × min(源带宽, Σ目标带宽)；kill -9 损失 ≤ 1 文件或 ≤ 2 s/目标。

### P3：单文件多核

- XXH3-128/BLAKE3 + 分块 Merkle；
- manifest 版本化；
- 断点续验、坏块定位；
- 与 MHL 的算法映射。

**退出标准**：单 4 GB 文件在 8 核 ≥ 4×；旧资产摘要不变。

### P4：规模化

- 百万文件扫描/索引；
- FTS 批量、shot 缓存；
- 元数据进程池；
- 设备画像与自适应并发。

**退出标准**：百万文件内存有界、DB 可控、UI 不卡。

---

## 10. 验收与基准

### 10.1 矩阵

| 维度 | 取值 |
|---|---|
| 文件大小 | 4 KB / 1 MB / 10 MB / 100 MB / 4 GB |
| 文件数 | 1k / 10k / 100k / 1M |
| 算法 | XXH64 / XXH3-128 / MD5 / SHA-256 |
| 源 | NVMe / USB 读卡器 / SMB / NFS |
| 目标 | 单 NVMe / 双 NVMe / 4×RAID0 / 100GbE |
| 并发 | 1 / 2 / 4 / 8 / 16 / 32 |
| 校验 | L0 / L1 / L2 / L3 |

### 10.2 指标

- 端到端吞吐（GB/s）、文件速率（files/s）；
- 有效带宽利用率；
- CPU 利用率、每核占用、GIL 等待（py-spy）；
- `iostat -x` 的 `await`、`aqu-sz`、`%util`；
- DB 提交/s、WAL 增长、事务 p99；
- UI 事件循环 p99、日志行数、内存；
- 校验覆盖率、误报/漏报、恢复点。

### 10.3 验收阈值

| 项 | 目标 |
|---|---|
| 数据面 | ≥ 85% × min(源, Σ目标) |
| 校验并行 | MD5/SHA 8 核 ≥ 4×；XXH64 不退化 |
| 备份并行 | 大文件 4 线程 ≥ 2×；小文件不退化 |
| 快照 | 10 万文件 ≤ 分钟级；无 O(N²) |
| UI | 事件循环 p99 < 50 ms |
| 崩溃恢复 | kill -9 损失 ≤ 1 文件或 ≤ 2 s/目标 |
| 校验准确性 | 注入故障 100% 检出，误报 0 |
| 兼容性 | 现有测试全绿；MHL 不回归 |

---

## 11. 风险与回退

| 风险 | 影响 | 缓解 |
|---|---|---|
| 原生扩展崩溃 | 整个应用退出 | 代码最小化；helper 进程隔离；纯 Python 回退 |
| ABI/wheel 不兼容 | 用户装不上/启动失败 | abi3 + cibuildwheel + 多平台 CI |
| GIL 使用错误 | 卡死/数据竞争 | 释放 GIL 的代码审查；TSan；压力测试 |
| 过度并行 | HDD 退化、内存膨胀 | 设备感知上限；有界队列 |
| SQLite 单写者 | 并行后新瓶颈 | 单写线程 + 批量 |
| UI 洪泛 | 主线程卡顿 | 10 Hz 聚合、环形日志 |
| 许可证 | 商业分发风险 | GPL 依赖法务评估；优先宽松许可 |
| macOS 公证失败 | 无法分发 | 逐 dylib 签名；Hardened Runtime |
| 摘要格式变更 | 客户不兼容 | 版本化算法；旧资产不重算 |
| 基准误导 | 页缓存/虚拟盘高估 | 冷缓存 + fsync + 目标硬件复测 |

---

## 12. 结论

1. **Python + C 不是"全量重写"**：哈希、JSON、图像已有成熟包；自研 C/Rust 只投数据面。
2. **跨平台的核心是工程化**：稳定 ABI、平台后端隔离、cibuildwheel 矩阵、PyInstaller 打包、签名/公证、纯 Python 回退。
3. **多线程要按算法与设备分层**：MD5/SHA-256 受益明显；XXH64 受 IO/内存限制；小文件并行是负收益。
4. **先做 P0 的 O(N²)/串行面**，再做 P1 的并行，最后才考虑原生数据面与分块多核；否则 C 扩展只会加速一个仍然串行的系统。
5. **百倍吞吐是系统工程**：消除写放大、减少读写遍数、填满设备队列、必要时硬件并行；线程和 C 是必要但不充分条件。

---

## 附录 A：建议的原生模块接口

```python
# DITWorkstation/Services/native_io.py
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from DITWorkstation.App import config
from DITWorkstation.Utils import logger


@dataclass(frozen=True)
class NativeCopyResult:
    digest_hex: str
    bytes_copied: int
    elapsed_s: float


def copy_hash_native(
    src: str | Path,
    dst: str | Path,
    algorithm: str,
    cancel_check: Callable[[], bool] | None = None,
) -> NativeCopyResult:
    """原生数据面；失败由调用方回退 Python。"""
    from DITWorkstation import _native  # 可选扩展

    return _native.copy_hash(str(src), str(dst), algorithm, cancel_check)
```

## 附录 B：构建与发布命令形态

```bash
# 构建多平台 wheel（示例）
python -m cibuildwheel --output-dir dist

# Linux wheel 修复
auditwheel repair dist/*.whl -w wheelhouse/

# macOS wheel 修复
delocate-wheel -w wheelhouse/ dist/*.whl

# Windows wheel 修复
delvewheel repair -w wheelhouse/ dist/*.whl
```

PyInstaller 注意：

- spec 中显式加入 `.so/.pyd/.dll/.dylib`；
- macOS 对每个嵌入库签名，再整体签名、公证；
- Windows 检查 VC Runtime 与 DLL 搜索路径；
- 目标机不编译，只加载 wheel 中的二进制。

## 附录 C：备份 journal 表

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

CREATE INDEX idx_bfp_job_status
    ON backup_file_progress(job_id, status);
```

每 1 s 或 1000 条批量 upsert；作业汇总行 1 Hz 更新；完成时写最终 manifest。

## 附录 D：基准复现

```bash
# 哈希多线程扩展：64×8 MB，1/2/4/8 线程，MD5/XXH64
python3 /tmp/bench_hash_focus.py

# 导入线程数、备份并行、复制两遍/一遍、快照放大
python3 /tmp/bench_dit_parallel.py
```

> 基准脚本为独立临时脚本，不写入仓库；生产环境需在目标 OS、文件系统、CPU、存储上重跑。
