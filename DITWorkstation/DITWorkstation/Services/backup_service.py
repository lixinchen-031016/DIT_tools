"""安全拷贝与多重备份服务"""

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from glob import escape
from pathlib import Path

from DITWorkstation.App import config
from DITWorkstation.Models import (
    BackupJob,
    BackupStatus,
    BackupTarget,
    ChecksumAlgorithm,
    CopyStatus,
    CopyTask,
)
from DITWorkstation.Services.checksum_service import ChecksumService
from DITWorkstation.Utils import (
    calculate_speed,
    format_size,
    get_checksum_service,
    logger,
    now_local,
    scan_files,
)
from DITWorkstation.Utils.common import (
    contained_path,
    local_path,
    normalize_name_key,
    portable_relative_path,
    sanitize_filename,
    stored_relative_path,
)

#: FAT32 单文件大小上限（4 GiB - 1 字节）
_FAT32_MAX_FILE_BYTES = 4 * 1024**3 - 1


class BackupService:
    """安全拷贝与多重备份服务"""

    def __init__(
        self, db_service=None, checksum_service: ChecksumService | None = None
    ):
        """注入 db_service 后，备份完成会持久化 job + 回写 asset.backup_locations。

        checksum_service 可注入；不传时取全局单例，与 MediaImportService 复用同一缓存，
        避免同一文件在「导入」和「备份」阶段被重复哈希。
        """
        self.checksum_service = checksum_service or get_checksum_service()
        self.db_service = db_service  # 可选，None 时退化为旧行为（仅文件系统操作）
        self._cancelled = False
        self._cancelled_lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._executor_lock = threading.Lock()
        self._persist_lock = threading.Lock()

    def scan_source(self, source_path: str) -> list[dict]:
        """
        扫描源目录，获取文件列表

        Returns:
            文件信息列表 [{path, size, name, relative}]
        """
        source = local_path(source_path)
        if not source.exists():
            raise FileNotFoundError(f"源路径不存在: {source_path}")

        files = []
        if source.is_file():
            stat = source.stat()
            files.append(
                {
                    "path": str(source),
                    "size": stat.st_size,
                    "name": source.name,
                    "relative": source.name,
                    "mtime_ns": stat.st_mtime_ns,
                }
            )
        else:
            for item in scan_files(source, strict=True):
                stat = item.stat()
                files.append(
                    {
                        "path": str(item),
                        "size": stat.st_size,
                        "name": item.name,
                        "relative": item.relative_to(source).as_posix(),
                        "mtime_ns": stat.st_mtime_ns,
                    }
                )
        seen: set[str] = set()
        for item_info in files:
            original_rel = item_info["relative"]
            mapped_parts: list[str] = []
            reasons: set[str] = set()
            for part in original_rel.split("/"):
                safe_part = sanitize_filename(part)
                if safe_part != part:
                    reasons.add("sanitize")
                mapped_parts.append(safe_part)
            mapped_rel = "/".join(mapped_parts)
            # 映射后仍须满足通用跨平台相对路径约束（末段已由 sanitize 保证）
            mapped_rel = portable_relative_path(mapped_rel).as_posix()
            key = normalize_name_key(mapped_rel)
            if key in seen:
                collision = Path(mapped_rel)
                index = 1
                while True:
                    candidate = (
                        collision.parent / f"{collision.stem}_{index}{collision.suffix}"
                    ).as_posix()
                    candidate_key = normalize_name_key(candidate)
                    if candidate_key not in seen:
                        mapped_rel = candidate
                        key = candidate_key
                        break
                    index += 1
                reasons.add("collision")
            seen.add(key)
            if mapped_rel != original_rel:
                item_info["relative"] = mapped_rel
                item_info["sanitized_from"] = original_rel
                info = {
                    "from": original_rel,
                    "to": mapped_rel,
                    "reasons": sorted(reasons) or ["data_safety"],
                }
                item_info["name_mapping"] = info
                logger.warning(
                    "备份文件名跨平台映射: "
                    f"{original_rel} -> {mapped_rel}（{', '.join(info['reasons'])}）"
                )
        return files

    @staticmethod
    def resolve_template_targets(
        target_paths: list[str], source_path: str
    ) -> list[str]:
        """展开备份模板目标路径中的安全占位符。"""
        source_name = Path(source_path).name or "source"
        return [
            str(path).replace("{source_name}", source_name) for path in target_paths
        ]

    def create_backup_job(
        self,
        source_path: str,
        target_paths: list[str],
        algorithm: ChecksumAlgorithm = ChecksumAlgorithm.XXHASH64,
    ) -> BackupJob:
        """创建备份作业"""
        job_id = str(uuid.uuid4())
        files = self.scan_source(source_path)
        total_bytes = sum(f["size"] for f in files)

        targets = []
        source = local_path(source_path).resolve()
        target_roots = set()
        for tp in target_paths:
            root = local_path(tp).resolve()
            key = normalize_name_key(root.as_posix())
            if (
                root.is_relative_to(source)
                or key in target_roots
                or (source.is_file() and (root / source.name).resolve() == source)
            ):
                raise ValueError(f"备份目标与源路径重叠或重复: {tp}")
            target_roots.add(key)
            target_name = Path(tp).name or tp
            targets.append(
                BackupTarget(
                    path=tp,
                    name=target_name,
                    total_files=len(files),
                    total_bytes=total_bytes,
                )
            )

        job = BackupJob(
            job_id=job_id,
            source_path=source_path,
            targets=targets,
            algorithm=algorithm,
            total_files=len(files),
            total_bytes=total_bytes,
        )
        job.__dict__["_files_cache"] = files
        return job

    def create_incremental_backup_job(
        self,
        source_path: str,
        target_paths: list[str],
        algorithm: ChecksumAlgorithm = ChecksumAlgorithm.XXHASH64,
        project_id: str | None = None,
    ) -> BackupJob:
        """创建增量备份作业。

        与最近一次覆盖同一来源及全部目标的成功备份快照比对 size/mtime。
        不变文件仍会在执行时确认目标文件存在且大小一致，避免错误跳过被
        人为删除的目标文件；它们不会再次复制或读取源文件计算哈希。
        """
        job = self.create_backup_job(source_path, target_paths, algorithm)
        if self.db_service is None:
            job.__dict__["_incremental"] = True
            return job

        requested = set(target_paths)
        previous = None
        for candidate in self.db_service.get_backup_jobs(project_id):
            if candidate.get("source_path") != source_path:
                continue
            completed_targets = {
                target.get("path")
                for target in candidate.get("targets", [])
                if target.get("status") == CopyStatus.COMPLETED.value
            }
            if requested.issubset(completed_targets) and candidate.get(
                "file_snapshots"
            ):
                previous = candidate
                break

        previous_by_relative = {
            item.get("relative"): item
            for item in (previous or {}).get("file_snapshots", [])
            if item.get("relative")
        }
        unchanged = 0
        for item in job.__dict__["_files_cache"]:
            old = previous_by_relative.get(item["relative"])
            if (
                old
                and old.get("size") == item["size"]
                and old.get("mtime_ns") == item["mtime_ns"]
            ):
                item["unchanged"] = True
                item["checksum"] = old.get("checksum", "")
                unchanged += 1
        job.__dict__["_incremental"] = True
        job.__dict__["_incremental_base_job_id"] = (previous or {}).get("job_id", "")
        job.__dict__["_unchanged_files"] = unchanged
        return job

    @staticmethod
    def _filesystem_type(path: str) -> str:
        """尽力识别目标目录所在文件系统类型（小写）。失败返回空串。"""
        try:
            if os.name == "nt":
                import ctypes

                kernel32 = ctypes.windll.kernel32
                volume_path = ctypes.create_unicode_buffer(260)
                if not kernel32.GetVolumePathNameW(str(path), volume_path, 260):
                    return ""
                fs_name = ctypes.create_unicode_buffer(64)
                if not kernel32.GetVolumeInformationW(
                    volume_path.value, None, 0, None, None, None, fs_name, 64
                ):
                    return ""
                return fs_name.value.lower()
            if sys.platform == "darwin":
                target = str(Path(path).resolve())
                result = subprocess.run(
                    ["mount"], capture_output=True, text=True, timeout=3, check=False
                )
                best_mount = ""
                best_type = ""
                for line in result.stdout.splitlines():
                    if " on " not in line or not line.rstrip().endswith(")"):
                        continue
                    _dev, rest = line.split(" on ", 1)
                    mount_point, tail = rest.rsplit(" (", 1)
                    fs_type = tail.rstrip(")").split(",", 1)[0].strip().lower()
                    mp = mount_point.rstrip("/") or "/"
                    if target == mp or target.startswith(mp.rstrip("/") + "/"):
                        if len(mp) > len(best_mount):
                            best_mount, best_type = mp, fs_type
                return best_type
            target = str(Path(path).resolve())
            best_mount, best_type = "", ""
            try:
                with open("/proc/mounts", encoding="utf-8") as handle:
                    for line in handle:
                        fields = line.split()
                        if len(fields) < 3:
                            continue
                        mp = fields[1].replace("\\040", " ").rstrip("/") or "/"
                        if target == mp or target.startswith(mp.rstrip("/") + "/"):
                            if len(mp) > len(best_mount):
                                best_mount, best_type = mp, fields[2].lower()
            except OSError:
                return ""
            return best_type
        except (OSError, ValueError, subprocess.SubprocessError):
            return ""

    @classmethod
    def _is_fat32_path(cls, path: str) -> bool:
        fs_type = cls._filesystem_type(path)
        return fs_type in ("fat32", "vfat", "msdos", "fat")

    def check_target_space(
        self,
        target_paths: list[str],
        total_bytes: int,
        file_sizes: list[int] | None = None,
    ) -> list[dict]:
        """备份前检查各目标磁盘剩余空间与 FAT32 单文件大小上限。

        Args:
            target_paths: 备份目标目录列表
            total_bytes: 需要的空间（源文件总大小）
            file_sizes: 可选，待备份单文件大小列表（用于预检 >4GiB FAT32 限制）

        Returns:
            每个目标一项：{"path", "free", "needed", "sufficient", "error",
            "fat32", "oversized_files"}
            - sufficient: 空间足够且无 FAT32 单文件超限
            - error: 目录不可达/空间不足/FAT32 限制时非空
        """
        # 未提供单文件大小时以总量保守预检（UI 始终传入实际单文件大小列表）
        sizes_to_check = [total_bytes] if file_sizes is None else file_sizes
        oversized = [
            int(size)
            for size in sizes_to_check
            if int(size) > _FAT32_MAX_FILE_BYTES
        ]
        results = []
        for tp in target_paths:
            try:
                usage = shutil.disk_usage(tp)
            except (OSError, ValueError) as e:
                results.append(
                    {
                        "path": tp,
                        "free": 0,
                        "needed": total_bytes,
                        "sufficient": False,
                        "error": str(e),
                        "fat32": False,
                        "oversized_files": 0,
                    }
                )
                continue
            is_fat32 = bool(oversized) and self._is_fat32_path(tp)
            errors = []
            if usage.free < total_bytes:
                errors.append(
                    f"剩余空间不足（需要 {format_size(total_bytes)}，"
                    f"剩余 {format_size(usage.free)}）"
                )
            if is_fat32:
                errors.append(
                    f"FAT32 单文件上限 4 GiB：{len(oversized)} 个文件超限"
                    f"（最大 {format_size(max(oversized))}）"
                )
            results.append(
                {
                    "path": tp,
                    "free": usage.free,
                    "needed": total_bytes,
                    "sufficient": not errors,
                    "error": "；".join(errors),
                    "fat32": is_fat32,
                    "oversized_files": len(oversized) if is_fat32 else 0,
                }
            )
        return results

    def verify_backup(
        self,
        project_id: str,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict:
        """独立校验项目已有备份的完整性。

        遍历项目素材的 backup_locations，借助备份作业记录推导每个目标
        目录下的文件相对路径，逐一检查文件存在性；素材已有校验和时再
        比对哈希，检测备份盘上的位错误或文件丢失。

        Args:
            project_id: 目标项目
            progress_callback: (current, total, message)
            cancel_check: 返回 True 时中止校验

        Returns:
            {"checked", "matched", "missing", "mismatch", "unhashable",
             "errors": [str]}
        """
        if self.db_service is None:
            raise ValueError("verify_backup 需要注入 db_service")

        self._set_cancelled(False)

        assets = (
            asset
            for asset in self.db_service.iter_project_assets(project_id)
            if asset.backup_locations
        )
        jobs = self.db_service.get_backup_jobs(project_id)

        # 目标目录 -> 备份作业源根 映射，用于推导目标文件相对路径
        loc_to_source = {}
        loc_to_snapshots = {}
        for j in jobs:
            for t in j["targets"]:
                location = t["path"]
                loc_to_source.setdefault(location, j["source_path"])
                snapshot_index = loc_to_snapshots.setdefault(location, {})
                for item in j.get("file_snapshots", []):
                    source_path = item.get("path")
                    relative = item.get("relative")
                    if source_path and relative:
                        snapshot_index[source_path] = relative

        stats = {
            "checked": 0,
            "matched": 0,
            "missing": 0,
            "mismatch": 0,
            "unhashable": 0,
            "errors": [],
        }
        total = sum(
            1
            for asset in self.db_service.iter_project_assets(project_id)
            if asset.backup_locations
        )
        for i, asset in enumerate(assets):
            if cancel_check and cancel_check():
                break
            if progress_callback:
                progress_callback(i, total, f"校验: {asset.file_name}")

            for loc in asset.backup_locations:
                dest = self._backup_dest_for_asset(
                    asset, loc, loc_to_source, loc_to_snapshots
                )
                stats["checked"] += 1
                if dest is None:
                    stats["missing"] += 1
                    continue

                dest_path = Path(dest)
                if not dest_path.exists():
                    stats["missing"] += 1
                    continue
                if not asset.checksum_value:
                    stats["unhashable"] += 1
                    continue

                try:
                    algo = ChecksumAlgorithm(asset.checksum_algorithm)
                except ValueError:
                    algo = ChecksumAlgorithm.XXHASH64
                try:
                    cached = self.checksum_service.compute_file_checksum_fresh(
                        str(dest_path), algo, cancel_check=cancel_check
                    )
                except InterruptedError:
                    break
                except (OSError, ValueError) as e:
                    stats["errors"].append(f"{asset.file_name}: {e}")
                    continue

                if cached.hash_value == asset.checksum_value:
                    stats["matched"] += 1
                else:
                    stats["mismatch"] += 1

        if progress_callback:
            progress_callback(total, total, "完成")
        self.db_service.record_operation(
            "备份校验",
            f"检查 {stats['checked']}，一致 {stats['matched']}，"
            f"缺失 {stats['missing']}，不一致 {stats['mismatch']}",
            project_id=project_id,
            status="success"
            if not (stats["missing"] or stats["mismatch"] or stats["errors"])
            else "error",
            object_type="project",
            object_id=project_id,
        )
        return stats

    def is_cancelled(self) -> bool:
        """线程安全查询取消状态（供独立校验等任务复用取消机制）。"""
        return self._is_cancelled()

    def _backup_dest_for_asset(
        self,
        asset,
        loc: str,
        loc_to_source: dict,
        loc_to_snapshots: dict | None = None,
    ) -> str | None:
        """推导素材在某个备份目标目录下的目标文件路径。

        优先使用持久化快照或备份作业源根计算相对路径；两者都不可用时，
        仅在目标目录两层内有限搜索，避免每个素材触发全盘递归扫描。
        """
        snapshot_index = (loc_to_snapshots or {}).get(loc, {})
        relative = snapshot_index.get(asset.file_path)
        try:
            root = local_path(loc)
            if not relative and (source := loc_to_source.get(loc)):
                try:
                    relative = stored_relative_path(asset.file_path, source)
                except (ValueError, OSError):
                    pass
            if relative and relative != ".":
                return str(contained_path(root, relative))
            name = portable_relative_path(asset.file_name)
            if len(name.parts) != 1:
                return None
            # 字面匹配含方括号的相机文件名。同名候选不自动选取。
            matches = []
            for prefix in ("", "*/", "*/*/"):
                for candidate in root.glob(prefix + escape(name.name)):
                    if candidate.is_file():
                        matches.append(
                            contained_path(root, candidate.relative_to(root).as_posix())
                        )
                        if len(matches) > 1:
                            return None
            if matches:
                return str(matches[0])
        except (OSError, ValueError, RuntimeError):
            pass
        return None

    def execute_backup(
        self,
        job: BackupJob,
        progress_callback: Callable[[str, float, str], None] | None = None,
        file_completed_callback: Callable[[str, CopyTask], None] | None = None,
        project_id: str | None = None,
        verify: bool | None = None,
    ) -> BackupJob:
        """
        执行备份作业（并行多目标）

        Args:
            job: 备份作业
            progress_callback: 进度回调 (target_path, progress, status_msg)
            file_completed_callback: 单文件完成回调
            project_id: 关联项目 ID。提供且 db_service 已注入时，
                        备份完成后会持久化 job + 把每个 target_path 回写到
                        匹配 asset 的 backup_locations 字段。
            verify: 拷贝后是否验证目标校验和；None 时取 config.verify_after_copy

        Returns:
            更新后的备份作业
        """
        self._set_cancelled(False)
        job.status = BackupStatus.RUNNING
        job.completed_at = None
        source = Path(job.source_path)

        files = getattr(job, "_files_cache", None)
        if files is None:
            logger.warning("文件缓存未找到，重新扫描源目录")
            files = self.scan_source(job.source_path)

        target_count = len(job.targets)
        if target_count == 0:
            job.status = BackupStatus.FAILED
            self._persist_snapshot(job, project_id)
            return job

        for target in job.targets:
            target.pending_files = [
                f.get("relative", Path(f["path"]).name) for f in files
            ]
            target.failed_files = []
            target.status = CopyStatus.PENDING
            target.error_message = ""
        self._persist_snapshot(job, project_id)

        with self._executor_lock:
            if self._executor:
                self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = ThreadPoolExecutor(max_workers=target_count)

        futures = {}
        for target in job.targets:
            future = self._executor.submit(
                self._copy_to_target,
                source,
                files,
                target,
                job.algorithm,
                progress_callback,
                file_completed_callback,
                verify,
                lambda: self._persist_snapshot(job, project_id),
            )
            futures[future] = target

        for future in as_completed(futures):
            target = futures[future]
            try:
                future.result()
            except Exception as e:
                target.status = CopyStatus.FAILED
                target.error_message = str(e)
                logger.error(f"备份目标失败 {target.path}: {e}")

        with self._executor_lock:
            if self._executor:
                self._executor.shutdown(wait=False)
                self._executor = None

        # 源卡复读校验（可选）：所有目标完成后重读源文件比对哈希，
        # 检测拷贝间隔内源介质内容变化（劣化/坏块）。
        job.source_reread_mismatches = []
        if getattr(config, "verify_source_reread", False) and any(
            t.status == CopyStatus.COMPLETED for t in job.targets
        ):
            job.source_reread_mismatches = self._reread_verify_source(
                files, job.algorithm, progress_callback
            )

        return self._finalize_and_persist(job, files, project_id)

    def _reread_verify_source(
        self,
        files: list[dict],
        algorithm: ChecksumAlgorithm,
        progress_callback: Callable[[str, float, str], None] | None = None,
    ) -> list[str]:
        """拷贝完成后复读源文件，与拷贝时记录的哈希比对。

        目标盘已按拷贝时哈希验证过；复读不一致说明源介质在拷贝间隔内
        内容发生变化（卡劣化/坏块），相关文件应重新导入备份。
        只记录警告，不改变备份作业状态。

        Returns:
            复读哈希不一致的相对路径列表。
        """
        mismatches: list[str] = []
        total = len(files)
        checked = 0
        for i, file_info in enumerate(files):
            if self._is_cancelled():
                break
            expected = file_info.get("checksum")
            if not expected:
                continue  # 跳过/未拷贝的文件没有拷贝时哈希可比
            src_file = Path(file_info["path"])
            if not src_file.is_file():
                continue
            checked += 1
            if progress_callback:
                self._report_progress(
                    progress_callback,
                    "source_reread",
                    i / max(1, total),
                    f"复读源文件: {src_file.name}",
                )
            try:
                actual = self.checksum_service.compute_file_checksum_fresh(
                    str(src_file), algorithm, cancel_check=self._is_cancelled
                )
            except (InterruptedError, OSError) as e:
                logger.warning(f"源文件复读失败 {src_file.name}: {e}")
                mismatches.append(file_info.get("relative", src_file.name))
                continue
            if actual.hash_value.lower() != expected.lower():
                relative = file_info.get("relative", src_file.name)
                mismatches.append(relative)
                logger.warning(
                    f"⚠️ 源文件复读哈希不一致（源卡可能劣化）: {relative}，"
                    f"拷贝时 {expected} / 复读 {actual.hash_value}"
                )
        if checked:
            logger.info(
                f"源卡复读校验完成: 比对 {checked} 个文件，不一致 {len(mismatches)} 个"
            )
        return mismatches

    def load_job(self, job_id: str) -> BackupJob | None:
        """从数据库恢复备份作业（含目标状态与失败文件列表），供断点续传/重试。

        Returns:
            恢复的 BackupJob；作业不存在或未注入 db_service 时返回 None
        """
        if self.db_service is None:
            return None
        raw = self.db_service.get_backup_job(job_id)
        if raw is None:
            return None
        try:
            job = BackupJob(
                job_id=raw["job_id"],
                source_path=raw["source_path"],
                algorithm=ChecksumAlgorithm(raw["algorithm"]),
                status=BackupStatus(raw["status"]),
                total_files=raw["total_files"],
                total_bytes=raw["total_bytes"],
                created_at=raw["created_at"],
                completed_at=raw["completed_at"],
            )
        except ValueError:
            job = BackupJob(job_id=raw["job_id"], source_path=raw["source_path"])

        failed_by_target = raw.get("failed_files_by_target", {})
        job.targets = []
        for t in raw["targets"]:
            try:
                status = CopyStatus(t["status"])
            except ValueError:
                status = CopyStatus.FAILED
            job.targets.append(
                BackupTarget(
                    path=t["path"],
                    name=t.get("name", ""),
                    status=status,
                    total_files=t.get("total_files", raw["total_files"]),
                    completed_files=t.get("completed_files", 0),
                    total_bytes=t.get("total_bytes", raw["total_bytes"]),
                    copied_bytes=t.get("copied_bytes", 0),
                    verified=t.get("verified", False),
                    error_message=t.get("error_message", ""),
                    failed_files=list(
                        failed_by_target.get(t["path"], t.get("failed_files", []))
                    ),
                    pending_files=list(t.get("pending_files", [])),
                )
            )
        job.__dict__["_files_cache"] = list(raw.get("file_snapshots", []))
        return job

    def retry_failed_files(
        self,
        job_id: str,
        project_id: str | None = None,
        progress_callback: Callable[[str, float, str], None] | None = None,
        file_completed_callback: Callable[[str, CopyTask], None] | None = None,
        verify: bool | None = None,
    ) -> BackupJob | None:
        """重试备份作业中失败的文件（断点续传语义）。

        从数据库恢复作业，仅对每个目标重新拷贝上次失败（failed_files）的文件；
        目标中已存在且校验一致的文件自动跳过。重试结果写回原作业记录
        （INSERT OR REPLACE 保留同一 job_id）。

        Args:
            job_id: 备份作业 ID
            project_id: 关联项目 ID（持久化与回写 backup_locations 使用）
            progress_callback: (target_path, progress, status_msg)
            file_completed_callback: 单文件完成回调
            verify: 拷贝后是否验证目标校验和；None 时取 config.verify_after_copy

        Returns:
            更新后的作业；作业不存在返回 None
        """
        job = self.load_job(job_id)
        if job is None:
            logger.warning(f"重试失败文件：备份作业不存在 {job_id}")
            return None

        retry_targets = [t for t in job.targets if t.failed_files]
        if not retry_targets:
            logger.info(f"重试失败文件：作业 {job_id} 没有失败文件记录，无需重试")
            return job

        self._set_cancelled(False)
        job.status = BackupStatus.RUNNING
        job.completed_at = None
        # 重试应以启动时持久化的快照为准，避免因介质慢/已拔出而重扫整个源目录。
        files = list(getattr(job, "_files_cache", []) or [])
        if not files:
            logger.warning("重试作业缺少源文件快照，回退为全量扫描")
            files = self.scan_source(job.source_path)
            job.__dict__["_files_cache"] = files
        file_by_rel = {f.get("relative"): f for f in files if f.get("relative")}

        with self._executor_lock:
            if self._executor:
                self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = ThreadPoolExecutor(max_workers=len(retry_targets))

        futures = {}
        for target in retry_targets:
            # 重置目标状态；total_files/total_bytes 保留历史值用于统计
            target.status = CopyStatus.COPYING
            failed_files, missing = [], []
            for relative in target.failed_files:
                item = file_by_rel.get(relative)
                if item is None:
                    missing.append(relative)
                    continue
                try:
                    stat = Path(item["path"]).stat()
                    if stat.st_size != item.get("size") or (
                        item.get("mtime_ns") is not None
                        and stat.st_mtime_ns != item["mtime_ns"]
                    ):
                        missing.append(relative)
                        continue
                except OSError:
                    missing.append(relative)
                    continue
                failed_files.append(item)
            target.failed_files = list(missing)
            target.pending_files = [
                f.get("relative", Path(f["path"]).name) for f in failed_files
            ]
            target.error_message = ""
            if missing:
                target.error_message = (
                    f"源文件不可用或已变化 {len(missing)} 个: "
                    + "、".join(missing[:10])
                )
            if not failed_files:
                # 失败文件在源目录中全部缺失，无法重试
                if missing:
                    target.status = CopyStatus.FAILED
                continue
            future = self._executor.submit(
                self._copy_to_target,
                Path(job.source_path),
                failed_files,
                target,
                job.algorithm,
                progress_callback,
                file_completed_callback,
                verify,
                lambda: self._persist_snapshot(job, project_id),
            )
            futures[future] = target

        for future in as_completed(futures):
            target = futures[future]
            try:
                future.result()
            except Exception as e:
                target.status = CopyStatus.FAILED
                target.error_message = str(e)
                logger.error(f"重试目标失败 {target.path}: {e}")

        with self._executor_lock:
            if self._executor:
                self._executor.shutdown(wait=False)
                self._executor = None

        return self._finalize_and_persist(
            job, files, project_id, operation_event="备份重试"
        )

    def _persist_snapshot(self, job: BackupJob, project_id: str | None):
        """持久化运行中任务快照；失败不阻断文件拷贝。"""
        if self.db_service is None:
            return
        try:
            with self._persist_lock:
                self.db_service.save_backup_job(job, project_id=project_id)
        except Exception as exc:
            logger.error(f"备份运行快照持久化失败（不影响文件备份）: {exc}")

    def _finalize_and_persist(
        self,
        job: BackupJob,
        files: list[dict],
        project_id: str | None,
        operation_event: str = "数据备份",
    ) -> BackupJob:
        """汇总作业状态、持久化并回写 asset.backup_locations（execute/retry 共用）。"""
        # 取消/进程中断留下的 pending 文件必须进入重试列表，不能被静默丢弃。
        for target in job.targets:
            if target.pending_files:
                target.failed_files = list(
                    dict.fromkeys(
                        list(target.failed_files) + list(target.pending_files)
                    )
                )
                target.pending_files = []
                if target.status == CopyStatus.CANCELLED:
                    target.status = CopyStatus.FAILED
                if not target.error_message:
                    target.error_message = "任务中断，未完成文件已转入重试队列"
        completed = all(t.status == CopyStatus.COMPLETED for t in job.targets)
        any_failed = any(t.status == CopyStatus.FAILED for t in job.targets)

        if completed:
            job.status = BackupStatus.COMPLETED
        elif any_failed and any(t.status == CopyStatus.COMPLETED for t in job.targets):
            job.status = BackupStatus.PARTIAL
        else:
            job.status = BackupStatus.FAILED

        job.completed_at = now_local()

        # 数据闭环：持久化 job + 回写 asset.backup_locations
        if self.db_service is not None:
            try:
                self.db_service.save_backup_job(job, project_id=project_id)
                # 仅对成功/部分成功的目标回写 backup_locations
                file_paths = [f["path"] for f in files]
                for t in job.targets:
                    if t.status == CopyStatus.COMPLETED:
                        self.db_service.add_backup_location_to_assets(
                            file_paths, t.path, project_id=project_id
                        )
                # 操作审计：记录备份结果（失败不影响备份本身）
                self.db_service.record_operation(
                    operation_event,
                    f"{job.status.value}：{len(files)} 个文件，"
                    f"{len(job.targets)} 个目标",
                    project_id=project_id,
                )
            except Exception as e:
                logger.error(
                    f"备份结果回写 DB 失败（不影响文件备份）: {e}", exc_info=True
                )

        return job

    def _copy_to_target(
        self,
        source: Path,
        files: list[dict],
        target: BackupTarget,
        algorithm: ChecksumAlgorithm,
        progress_callback: Callable | None,
        file_completed_callback: Callable | None,
        verify: bool | None = None,
        persist_callback: Callable[[], None] | None = None,
    ):
        """拷贝文件到单个目标。

        单个文件失败不中断整个目标：记录错误后继续拷贝其余文件，
        结束时目标状态为 FAILED（部分文件成功），由 execute_backup 汇总
        为 BackupStatus.PARTIAL / FAILED。
        """
        if verify is None:
            verify = config.verify_after_copy
        try:
            target_path = local_path(target.path)
            if target_path.resolve().is_relative_to(source.resolve()):
                raise ValueError("目标不能位于源目录中")
            target_path.mkdir(parents=True, exist_ok=True)
        except (ValueError, OSError) as e:
            target.status = CopyStatus.FAILED
            target.error_message = f"无法创建目标目录: {e}"
            return
        target.status = CopyStatus.COPYING

        file_count = len(files)
        failed_files = []  # 失败文件的相对路径（完整列表，供重试）
        failed_errors = {}  # relative -> error message
        for i, file_info in enumerate(files):
            if self._is_cancelled():
                target.status = CopyStatus.CANCELLED
                return

            src_file = Path(file_info["path"])
            relative = file_info.get("relative", src_file.name)
            staging = None

            try:
                dest_file = contained_path(target_path, relative)
                if dest_file.is_symlink() or (
                    dest_file.exists() and dest_file.samefile(src_file)
                ):
                    raise ValueError(f"目标为链接或与源文件相同: {relative}")
                dest_file.parent.mkdir(parents=True, exist_ok=True)
            except (OSError, ValueError, RuntimeError) as e:
                failed_files.append(relative)
                failed_errors[relative] = f"无法创建目录: {e}"
                if relative in target.pending_files:
                    target.pending_files.remove(relative)
                target.failed_files = list(failed_files)
                if persist_callback:
                    persist_callback()
                continue

            try:
                # 断点续传：目标已存在且大小一致时，校验一致则跳过拷贝。
                # 源校验和命中导入/首次备份缓存，几乎免费；目标只需读一次哈希。
                try:
                    dest_size = dest_file.stat().st_size
                except OSError:
                    dest_size = None
                if dest_size == file_info["size"]:
                    # 增量作业已用上一份快照确认源文件未变化；这里只确认目标仍
                    # 存在且大小一致，避免每次重复备份都重新读取源/目标计算哈希。
                    if file_info.get("unchanged"):
                        target.completed_files += 1
                        target.copied_bytes += file_info["size"]
                        if relative in target.pending_files:
                            target.pending_files.remove(relative)
                        if persist_callback:
                            persist_callback()
                        if file_completed_callback:
                            file_completed_callback(
                                target.path,
                                CopyTask(
                                    source_path=str(src_file),
                                    dest_path=str(dest_file),
                                    file_size=file_info["size"],
                                    status=CopyStatus.COMPLETED,
                                    progress=1.0,
                                    source_checksum=file_info.get("checksum", ""),
                                    speed_mbps=0.0,
                                ),
                            )
                        continue
                    try:
                        src_hash = self.checksum_service.compute_file_checksum(
                            str(src_file),
                            algorithm,
                            cancel_check=self._is_cancelled,
                        )
                        if self.checksum_service.verify_file(
                            str(dest_file),
                            src_hash.hash_value,
                            algorithm,
                            cancel_check=self._is_cancelled,
                        ):
                            target.completed_files += 1
                            target.copied_bytes += file_info["size"]
                            if relative in target.pending_files:
                                target.pending_files.remove(relative)
                            if persist_callback:
                                persist_callback()
                            if file_completed_callback:
                                task = CopyTask(
                                    source_path=str(src_file),
                                    dest_path=str(dest_file),
                                    file_size=file_info["size"],
                                    status=CopyStatus.COMPLETED,
                                    progress=1.0,
                                    source_checksum=src_hash.hash_value,
                                    speed_mbps=0.0,
                                )
                                file_completed_callback(target.path, task)
                            continue
                    except InterruptedError:
                        target.status = CopyStatus.CANCELLED
                        return
                    except Exception as e:
                        logger.warning(f"断点校验失败，重新拷贝 {src_file.name}: {e}")

                # Windows 要求先关闭句柄。临时文件与目标同卷，校验通过才替换。
                with tempfile.NamedTemporaryFile(
                    dir=dest_file.parent, prefix=".dit-", delete=False
                ) as temp:
                    staging = Path(temp.name)
                start_time = time.time()
                # 边拷贝边计算源校验和：单次读盘，替代「先哈希再拷贝」的两次读盘
                source_checksum = self.checksum_service.copy_file_with_checksum(
                    str(src_file),
                    str(staging),
                    algorithm,
                    lambda p, i=i, src_file=src_file: self._report_progress(
                        progress_callback,
                        target.path,
                        (i + p) / file_count,
                        f"拷贝: {src_file.name}",
                    ),
                    cancel_check=self._is_cancelled,
                )
                # 该值随任务快照持久化，供未来的增量判定及交付报告使用。
                file_info["checksum"] = source_checksum.hash_value
                checksum_time = time.time()

                if verify:
                    self._report_progress(
                        progress_callback,
                        target.path,
                        (i + 0.9) / file_count,
                        f"验证: {src_file.name}",
                    )
                    verified = self.checksum_service.verify_file(
                        str(staging),
                        source_checksum.hash_value,
                        algorithm,
                        cancel_check=self._is_cancelled,
                    )
                    if not verified:
                        raise OSError(f"校验和验证失败: {src_file.name}")

                if self._is_cancelled():
                    raise InterruptedError("备份已取消")
                staging.replace(dest_file)
                staging = None
                target.completed_files += 1
                target.copied_bytes += file_info["size"]
                if relative in target.pending_files:
                    target.pending_files.remove(relative)
                if persist_callback:
                    persist_callback()

                elapsed = checksum_time - start_time
                speed = calculate_speed(elapsed, file_info["size"])

                if file_completed_callback:
                    task = CopyTask(
                        source_path=str(src_file),
                        dest_path=str(dest_file),
                        file_size=file_info["size"],
                        status=CopyStatus.COMPLETED,
                        progress=1.0,
                        source_checksum=source_checksum.hash_value,
                        speed_mbps=speed,
                    )
                    file_completed_callback(target.path, task)

            except InterruptedError:
                # 用户取消：不记为失败文件
                target.status = CopyStatus.CANCELLED
                return
            except Exception as e:
                failed_files.append(relative)
                failed_errors[relative] = str(e)
                if relative in target.pending_files:
                    target.pending_files.remove(relative)
                target.failed_files = list(failed_files)
                if persist_callback:
                    persist_callback()
                logger.error(f"文件拷贝失败 {relative}: {e}")
            finally:
                if staging is not None:
                    try:
                        staging.unlink(missing_ok=True)
                    except OSError as exc:
                        logger.warning(f"临时文件清理失败: {staging}: {exc}")

        if self._is_cancelled():
            target.status = CopyStatus.CANCELLED
            return
        target.failed_files = failed_files
        if persist_callback:
            persist_callback()
        if failed_files:
            target.status = CopyStatus.FAILED
            shown = "；".join(
                f"{Path(r).name}: {failed_errors.get(r, '')}" for r in failed_files[:20]
            )
            if len(failed_files) > 20:
                shown += f"…（共 {len(failed_files)} 个文件失败）"
            target.error_message = shown
            logger.error(f"备份目标部分失败 {target.path}: {len(failed_files)} 个文件")
            return
        target.status = CopyStatus.COMPLETED
        target.verified = True
        self._report_progress(progress_callback, target.path, 1.0, "完成")

    def _report_progress(
        self, callback: Callable | None, target_path: str, progress: float, message: str
    ):
        """报告进度"""
        if callback:
            callback(target_path, progress, message)

    def _is_cancelled(self) -> bool:
        """线程安全检查取消状态"""
        with self._cancelled_lock:
            return self._cancelled

    def _set_cancelled(self, value: bool):
        """线程安全设置取消状态"""
        with self._cancelled_lock:
            self._cancelled = value

    def cancel(self):
        """取消备份"""
        self._set_cancelled(True)
        with self._executor_lock:
            if self._executor:
                self._executor.shutdown(wait=False, cancel_futures=True)

    def generate_mhl_report(self, job: BackupJob) -> str:
        """
        生成 ASC MHL v2 规范格式的校验清单（Media Hash List）

        兼容 Silverstack / OffShoot(Hedge) / YoYotta 等行业标准工具读取。

        Returns:
            ASC MHL XML 字符串
        """
        from DITWorkstation.Services.mhl_service import generate_asc_mhl

        files = getattr(job, "_files_cache", None)
        if files is None:
            files = self.scan_source(job.source_path)

        prepared: list[dict] = []
        for file_info in files:
            src_file = Path(file_info["path"])
            checksum = self.checksum_service.compute_file_checksum(
                str(src_file), job.algorithm
            )
            item = {
                "path": file_info["path"],
                "relative": file_info.get("relative", src_file.name),
                "size": file_info["size"],
                "checksum": checksum.hash_value,
            }
            if file_info.get("mtime_ns"):
                item["last_modification_date"] = (
                    datetime.fromtimestamp(file_info["mtime_ns"] / 1e9)
                    .astimezone()
                    .isoformat(timespec="seconds")
                )
            prepared.append(item)

        return generate_asc_mhl(prepared, job.algorithm, source_root=job.source_path)

    def verify_mhl_files(
        self,
        mhl_path: str,
        root_dir: str,
        progress_callback=None,
        cancel_check=None,
    ):
        """按外部 MHL 清单逐文件校验目录内容（交接素材核验）。

        Args:
            mhl_path: MHL XML 清单文件路径
            root_dir: 清单内相对路径的基准目录
            progress_callback: (completed, total, message) 进度回调
            cancel_check: 取消回调

        Returns:
            MHLVerifyResult
        """
        from DITWorkstation.Services.mhl_service import verify_against_mhl

        return verify_against_mhl(
            mhl_path,
            root_dir,
            self.checksum_service,
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
