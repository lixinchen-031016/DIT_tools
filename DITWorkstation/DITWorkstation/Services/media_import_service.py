"""媒体导入服务"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path

from DITWorkstation.App import config
from DITWorkstation.Models import AssetType, ChecksumAlgorithm, MediaAsset
from DITWorkstation.Services.checksum_service import ChecksumService
from DITWorkstation.Services.database_service import DatabaseService
from DITWorkstation.Services.metadata_service import get_metadata_backfill_queue
from DITWorkstation.Utils import (
    find_overwrite_conflicts,
    get_checksum_service,
    get_metadata_service,
    logger,
    normalize_path,
    now_local,
    path_is_within,
)
from DITWorkstation.Utils.common import (
    apply_macos_storage_exclusions,
    copy_file_metadata,
    ensure_user_writable,
    file_created_timestamp,
    path_key,
    reserve_copy_path,
    sanitize_filename,
)
from DITWorkstation.Utils.scanner import iter_scan_file_stats


class _NullContext:
    """当校验和服务不支持批量缓存上下文时的占位上下文管理器。"""

    def __enter__(self):
        return None

    def __exit__(self, exc_type, exc, tb):
        return False


class MediaImportService:
    """媒体导入服务"""

    def __init__(
        self,
        db_service: DatabaseService | None = None,
        checksum_service: ChecksumService | None = None,
    ):
        # 优先使用注入的 checksum_service，否则取全局单例（避免重复计算缓存）
        self.checksum_service = checksum_service or get_checksum_service()
        self.metadata_service = get_metadata_service()
        self.db_service = db_service or DatabaseService()
        # 复制模式唯一命名互斥锁：并发导入同目录时避免文件名竞态
        self._copy_lock = threading.Lock()

    def classify_media_type(self, file_path: str) -> AssetType:
        """
        判断媒体类型

        Args:
            file_path: 文件路径

        Returns:
            资产类型
        """
        ext = Path(file_path).suffix.lower()
        if ext in config.raw_extensions:
            return AssetType.RAW
        elif ext in config.image_extensions:
            return AssetType.IMAGE
        elif ext in config.video_extensions:
            return AssetType.VIDEO
        elif ext in config.audio_extensions:
            return AssetType.AUDIO
        else:
            return AssetType.OTHER

    def scan_media_folder(
        self,
        folder: str,
        recursive: bool = True,
        include_images: bool = True,
        include_videos: bool = True,
        include_raw: bool = True,
        include_audio: bool = False,
        cancel_check: Callable[[], bool] | None = None,
        progress_callback: Callable[[str, float, str], None] | None = None,
    ) -> list[Path]:
        files, _metadata = self.scan_media_folder_with_metadata(
            folder,
            recursive=recursive,
            include_images=include_images,
            include_videos=include_videos,
            include_raw=include_raw,
            include_audio=include_audio,
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
        return files

    def _scan_extensions(
        self,
        *,
        include_images: bool = True,
        include_videos: bool = True,
        include_raw: bool = True,
        include_audio: bool = False,
    ) -> list[str]:
        extensions: list[str] = []
        if include_images:
            extensions.extend(config.image_extensions)
        if include_videos:
            extensions.extend(config.video_extensions)
        if include_raw:
            extensions.extend(config.raw_extensions)
        if include_audio:
            extensions.extend(config.audio_extensions)
        return extensions

    def scan_media_folder_streaming(
        self,
        folder: str,
        *,
        recursive: bool = True,
        include_images: bool = True,
        include_videos: bool = True,
        include_raw: bool = True,
        include_audio: bool = False,
        cancel_check: Callable[[], bool] | None = None,
        progress_callback: Callable[[str, float, str], None] | None = None,
        batch_callback: Callable[[list[tuple[str, int, float, str]]], None]
        | None = None,
        cloud_placeholders: list[str] | None = None,
        batch_size: int | None = None,
    ) -> dict:
        """流式扫描媒体目录，按批回调记录且不保留全量文件列表/元数据字典。

        每条记录为 ``(path, size, mtime, asset_type_value)``。适合数十万级
        目录的导入页增量渲染；需要完整列表的旧调用方继续使用
        ``scan_media_folder_with_metadata``。
        """
        folder_path = Path(folder)
        if not folder_path.exists():
            raise FileNotFoundError(f"文件夹不存在: {folder}")
        extensions = self._scan_extensions(
            include_images=include_images,
            include_videos=include_videos,
            include_raw=include_raw,
            include_audio=include_audio,
        )
        if not extensions:
            return {"count": 0, "total_size": 0, "cloud_placeholders": []}
        placeholders = cloud_placeholders if cloud_placeholders is not None else []
        threshold = max(1, int(batch_size or config.scan_batch_size))
        batch: list[tuple[str, int, float, str]] = []
        total_count = 0
        total_size = 0

        def flush_batch() -> None:
            nonlocal batch
            if batch and batch_callback is not None:
                batch_callback(batch)
            batch = []

        for file_path, item_stat in iter_scan_file_stats(
            folder_path,
            extensions,
            recursive=recursive,
            cancel_check=cancel_check,
            progress_callback=progress_callback,
            cloud_placeholder_callback=placeholders.append,
            batch_size=threshold,
        ):
            asset_type = self.classify_media_type(str(file_path))
            batch.append(
                (
                    str(file_path),
                    item_stat.st_size,
                    item_stat.st_mtime,
                    asset_type.value,
                )
            )
            total_count += 1
            total_size += item_stat.st_size
            if len(batch) >= threshold:
                flush_batch()
        flush_batch()
        logger.info(
            f"流式扫描文件夹完成: {folder}, 发现 {total_count} 个媒体文件"
            + (f", 跳过云占位 {len(placeholders)} 个" if placeholders else "")
        )
        return {
            "count": total_count,
            "total_size": total_size,
            "cloud_placeholders": list(placeholders),
        }

    def scan_media_folder_with_metadata(
        self,
        folder: str,
        recursive: bool = True,
        include_images: bool = True,
        include_videos: bool = True,
        include_raw: bool = True,
        include_audio: bool = False,
        cancel_check: Callable[[], bool] | None = None,
        progress_callback: Callable[[str, float, str], None] | None = None,
        cloud_placeholders: list[str] | None = None,
        batch_callback: Callable[[list[tuple[Path, os.stat_result]]], None]
        | None = None,
        batch_size: int | None = None,
    ) -> tuple[list[Path], dict[str, tuple[int, float]]]:
        """
        扫描文件夹中的媒体文件

        Args:
            folder: 文件夹路径
            recursive: 是否递归扫描
            include_images: 包含图片
            include_videos: 包含视频
            include_raw: 包含RAW文件
            include_audio: 包含音频

        Returns:
            媒体文件路径列表
        """
        folder_path = Path(folder)
        if not folder_path.exists():
            raise FileNotFoundError(f"文件夹不存在: {folder}")

        extensions = self._scan_extensions(
            include_images=include_images,
            include_videos=include_videos,
            include_raw=include_raw,
            include_audio=include_audio,
        )

        if not extensions:
            return [], {}

        placeholders = cloud_placeholders if cloud_placeholders is not None else []
        media_files = []
        metadata = {}
        for file_path, item_stat in iter_scan_file_stats(
            folder_path,
            extensions,
            recursive=recursive,
            cancel_check=cancel_check,
            progress_callback=progress_callback,
            cloud_placeholder_callback=placeholders.append,
            batch_callback=batch_callback,
            batch_size=batch_size or config.scan_batch_size,
        ):
            media_files.append(file_path)
            metadata[str(file_path)] = (item_stat.st_size, item_stat.st_mtime)

        logger.info(
            f"扫描文件夹完成: {folder}, 发现 {len(media_files)} 个媒体文件"
            + (f", 跳过云占位 {len(placeholders)} 个" if placeholders else "")
        )
        return media_files, metadata

    def scan_multiple_folders(
        self, folders: list[str], recursive: bool = True, **kwargs
    ) -> list[Path]:
        """
        扫描多个文件夹

        Args:
            folders: 文件夹路径列表
            recursive: 是否递归
            **kwargs: 其他扫描参数

        Returns:
            去重后的媒体文件列表
        """
        all_files = set()
        for folder in folders:
            try:
                files = self.scan_media_folder(folder, recursive, **kwargs)
                all_files.update(files)
            except Exception as e:
                logger.warning(f"扫描文件夹失败 {folder}: {e}")
        return sorted(all_files)

    def get_file_info(self, file_path: str) -> dict:
        """
        获取文件基本信息

        Args:
            file_path: 文件路径

        Returns:
            文件信息字典
        """
        path = Path(file_path)
        stat = path.stat()
        asset_type = self.classify_media_type(file_path)

        return {
            "path": str(path),
            "name": path.name,
            "suffix": path.suffix.lower(),
            "size": stat.st_size,
            "modified": datetime.fromtimestamp(stat.st_mtime),
            "created": datetime.fromtimestamp(file_created_timestamp(stat)),
            "asset_type": asset_type.value,
        }

    def preflight_import(
        self,
        file_paths: list[str],
        *,
        copy_to_workspace: bool,
        workspace_dir: str | None = None,
        source_root: str | None = None,
    ) -> dict:
        """后台预检：目标冲突、空间、FAT32 单文件上限、源/目标嵌套关系。

        不触碰 Qt，可在后台线程安全执行。返回统一结构供 UI 提示。
        """
        total_size = 0
        oversized = False
        for file_path in file_paths:
            try:
                size = os.path.getsize(file_path)
            except OSError:
                size = 0
            total_size += size
            if size > 4 * 1024**3 - 1:
                oversized = True
        result = {
            "ok": True,
            "error_code": "",
            "error": "",
            "warning": "",
            "total_size": total_size,
            "oversized": oversized,
            "conflicts": [],
            "free_space": None,
        }
        if not copy_to_workspace:
            return result
        if not workspace_dir:
            result.update(
                ok=False,
                error_code="missing_workspace",
                error="请先选择项目/工作区",
            )
            return result
        target_root = Path(workspace_dir).expanduser()
        if source_root:
            try:
                if path_is_within(
                    target_root.absolute(),
                    Path(source_root).expanduser().absolute(),
                ):
                    result.update(
                        ok=False,
                        error_code="target_inside_source",
                        error="复制目标位于源目录中。请把目标目录移到源目录之外。",
                    )
                    return result
            except OSError:
                pass
        if oversized:
            try:
                from DITWorkstation.Services.backup_service import BackupService

                if BackupService._is_fat32_path(str(target_root)):
                    result.update(
                        ok=False,
                        error_code="fat32_oversize",
                        error="目标卷使用 FAT32，无法保存大于 4 GiB 的单个文件。",
                    )
                    return result
            except OSError:
                pass
        try:
            usage_path = target_root if target_root.exists() else target_root.parent
            free = shutil.disk_usage(usage_path).free
            result["free_space"] = free
            if free < total_size:
                from DITWorkstation.Utils import format_size

                result.update(
                    ok=False,
                    error_code="insufficient_space",
                    error=f"目标剩余空间不足。需要 {format_size(total_size)}。",
                )
                return result
        except OSError as exc:
            result["warning"] = f"无法预检目标剩余空间: {exc}"
        try:
            source_names = [Path(p).name for p in file_paths]
            conflicts = find_overwrite_conflicts(source_names, [workspace_dir])
            if conflicts:
                names = next(iter(conflicts.values()))
                result["conflicts"] = names
        except Exception as exc:
            result["warning"] = (
                result["warning"] + "；" if result["warning"] else ""
            ) + f"覆盖冲突检测失败: {exc}"
        return result

    def import_assets(
        self,
        project_id: str,
        file_paths: list[str],
        compute_checksum: bool = True,
        read_metadata: bool = True,
        copy_to_workspace: bool = False,
        workspace_dir: str | None = None,
        source_root: str | None = None,
        log_id: str | None = None,
        scene: str = "",
        shot: str = "",
        progress_callback: Callable[[str, float, str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        persistence_mode: str | None = None,
        metadata_mode: str | None = None,
        metadata_timeout: float | None = None,
        byte_progress_callback: Callable[[int, int, float], None] | None = None,
    ) -> dict:
        """
        导入素材到项目

        Args:
            project_id: 项目ID
            file_paths: 文件路径列表
            compute_checksum: 是否计算校验和
            read_metadata: 是否读取元数据
            copy_to_workspace: 是否复制到工作区
            workspace_dir: 工作区目录（复制模式下必填）
            log_id: 关联的拍摄日志ID（可选）
            scene: 场景号（可选，关联日志后自动填充）
            shot: 镜头号（可选，关联日志后自动填充）
            progress_callback: 进度回调 (target, progress, message)
            cancel_check: 取消检查回调，返回 True 时中断导入
            persistence_mode: 持久化档位 fast/standard/strict
            metadata_mode: 元数据模式 fast/standard/full
            metadata_timeout: 单文件元数据读取超时秒数
            byte_progress_callback: 字节级进度回调 (done_bytes, total_bytes, MB/s)

        Returns:
            导入结果统计

        性能说明：
        - 批量查重：一次 IN 查询取回全部已存在路径，替代逐文件 SELECT（N+1 优化）
        - 并行处理：元数据/校验和读取使用线程池（config.max_import_workers），
          大卡导入时显著缩短耗时；单文件失败不影响其余文件
        """
        started_at = time.perf_counter()
        effective_persistence = persistence_mode or config.import_persistence_mode
        effective_metadata_mode = metadata_mode or config.import_metadata_mode
        effective_metadata_timeout = (
            config.metadata_read_timeout_seconds
            if metadata_timeout is None
            else metadata_timeout
        )
        total = len(file_paths)
        if total == 0:
            return {
                "total": 0,
                "imported": 0,
                "skipped": 0,
                "failed": 0,
                "cancelled": False,
                "details": [],
            }

        total_bytes = 0
        for candidate in file_paths:
            try:
                if os.path.isfile(candidate):
                    total_bytes += os.path.getsize(candidate)
            except OSError:
                pass
        byte_state = {"done": 0, "last_emit": 0.0, "max": total_bytes}
        byte_lock = threading.Lock()

        def _report_bytes(delta: int) -> None:
            if byte_progress_callback is None or total_bytes <= 0 or delta <= 0:
                return
            callback = None
            with byte_lock:
                new_done = min(total_bytes, byte_state["done"] + delta)
                if new_done <= byte_state["done"]:
                    return
                byte_state["done"] = new_done
                now = time.monotonic()
                if new_done >= total_bytes or now - byte_state["last_emit"] >= 0.08:
                    byte_state["last_emit"] = now
                    elapsed = max(0.001, time.perf_counter() - started_at)
                    callback = byte_progress_callback
                    speed = (new_done / (1024 * 1024)) / elapsed
                    done_snapshot = new_done
            if callback is not None:
                callback(done_snapshot, total_bytes, speed)

        metadata_queued = 0
        metadata_lock = threading.Lock()

        def _on_metadata_timeout(asset_id: str, file_path: str, asset_type: str):
            nonlocal metadata_queued
            with metadata_lock:
                metadata_queued += 1
            logger.warning(f"元数据读取超时，已加入后台回填队列: {file_path}")
            get_metadata_backfill_queue().enqueue(
                project_id=project_id,
                asset_id=asset_id,
                file_path=file_path,
                asset_type=asset_type,
                db_service=self.db_service,
                timeout=max(1.0, effective_metadata_timeout),
            )

        # 批量查重：一次查询拿回全部已存在路径（N+1 优化）；用平台路径比较键
        # （Windows normcase 忽略大小写）避免仅大小写不同的路径重复入库。
        existing_paths = {
            path_key(item)
            for item in self.db_service.existing_asset_paths(project_id, file_paths)
        }

        dedup_lock = threading.Lock()
        assets: list[MediaAsset] = []
        details: list[dict] = []
        name_mappings: list[dict] = []
        name_mapping_count = 0
        name_mapping_samples: list[dict] = []
        imported = skipped = failed = 0
        cancelled = False

        def flush_assets() -> None:
            nonlocal imported, failed, assets
            if not assets:
                return
            batch = assets
            assets = []
            try:
                inserted = self.db_service.add_media_assets_batch(batch)
                if inserted != len(batch):
                    raise RuntimeError("数据库批量写入数量不匹配")
            except Exception as exc:
                failed += len(batch)
                imported -= len(batch)
                error = str(exc) or "素材记录写入数据库失败"
                for asset in batch:
                    if asset.is_working_copy:
                        try:
                            Path(asset.file_path).unlink(missing_ok=True)
                        except OSError:
                            pass
                    if len(details) < 200:
                        details.append(
                            {
                                "path": asset.original_path or asset.file_path,
                                "status": "failed",
                                "error": error,
                            }
                        )

        def _import_one(file_path: str):
            """处理单个文件；返回 (status, detail_dict, asset_or_None)"""
            if cancel_check and cancel_check():
                return "cancelled", {"path": file_path, "status": "cancelled"}, None
            try:
                path = Path(file_path)
                if not path.exists():
                    return (
                        "skipped",
                        {
                            "path": file_path,
                            "status": "skipped",
                            "reason": "文件不存在",
                        },
                        None,
                    )
                fp_key = path_key(str(path))
                with dedup_lock:
                    if fp_key in existing_paths:
                        return (
                            "skipped",
                            {
                                "path": file_path,
                                "status": "skipped",
                                "reason": "已存在",
                            },
                            None,
                        )
                    # 先占位，防止同批重复路径并发重复导入；失败时回退
                    existing_paths.add(fp_key)
                try:
                    final_path = str(path)
                    is_copy = False
                    original_path = ""
                    name_mapping = None
                    if copy_to_workspace:
                        if not workspace_dir:
                            raise ValueError("复制模式需要指定工作区目录")
                        # workspace_dir 已由调用方构造为完整目标目录（含项目名），
                        # 此处只做复制，不再拼接项目名（避免重复嵌套）。
                        source_size = 0
                        try:
                            source_size = path.stat().st_size
                        except OSError:
                            pass
                        copy_progress_state = {"added": 0}

                        def _on_copy_progress(
                            fraction: float, _size=source_size
                        ) -> None:
                            target_bytes = int(_size * max(0.0, min(1.0, fraction)))
                            delta = target_bytes - copy_progress_state["added"]
                            if delta > 0:
                                copy_progress_state["added"] = target_bytes
                                _report_bytes(delta)

                        dest_path, copied_checksum = (
                            self._copy_to_workspace_with_checksum(
                                path,
                                workspace_dir,
                                source_root=source_root,
                                compute_checksum=compute_checksum,
                                persistence_mode=effective_persistence,
                                progress_callback=(
                                    _on_copy_progress
                                    if byte_progress_callback
                                    else None
                                ),
                            )
                        )
                        final_path = str(dest_path)
                        is_copy = True
                        original_path = str(path)
                        if dest_path.name != path.name:
                            sanitized_name = sanitize_filename(path.name)
                            reasons = []
                            if sanitized_name != path.name:
                                reasons.append("sanitize")
                            if dest_path.name != sanitized_name:
                                reasons.append("collision")
                            name_mapping = {
                                "from": path.name,
                                "to": dest_path.name,
                                "reasons": reasons or ["data_safety"],
                            }

                    asset = self._create_asset(
                        project_id=project_id,
                        file_path=final_path,
                        compute_checksum=compute_checksum,
                        is_working_copy=is_copy,
                        original_path=original_path,
                        read_metadata=read_metadata,
                        log_id=log_id,
                        scene=scene,
                        shot=shot,
                        cancel_check=cancel_check,
                        checksum_override=(
                            copied_checksum.hash_value
                            if is_copy and copied_checksum is not None
                            else None
                        ),
                        metadata_mode=effective_metadata_mode,
                        metadata_timeout=effective_metadata_timeout,
                        metadata_timeout_callback=_on_metadata_timeout,
                    )
                    if copy_to_workspace:
                        added = copy_progress_state.get("added", 0)
                        if source_size > added:
                            _report_bytes(source_size - added)
                    else:
                        try:
                            _report_bytes(path.stat().st_size)
                        except OSError:
                            pass
                    detail: dict[str, Any] = {
                        "path": file_path,
                        "status": "imported",
                        "asset_id": asset.asset_id,
                    }
                    if name_mapping is not None:
                        detail["name_mapping"] = name_mapping
                    return ("imported", detail, asset)
                except Exception:
                    with dedup_lock:
                        existing_paths.discard(fp_key)
                    raise
            except Exception as e:
                if isinstance(e, InterruptedError) and cancel_check and cancel_check():
                    return "cancelled", {"path": file_path, "status": "cancelled"}, None
                logger.error(f"导入失败 {file_path}: {e}")
                return (
                    "failed",
                    {"path": file_path, "status": "failed", "error": str(e)},
                    None,
                )

        worker_count = max(1, config.max_import_workers)
        pending_limit = worker_count * 2
        pool = ThreadPoolExecutor(max_workers=worker_count)
        file_iterator = iter(file_paths)
        futures = {}
        processed = 0
        max_queue_depth = 0
        defer_persist = getattr(self.checksum_service, "defer_persistent_cache", None)
        if callable(defer_persist):
            from typing import Any, cast

            persist_context = cast(Any, defer_persist())
        else:
            persist_context = _NullContext()

        def submit_until_full() -> None:
            nonlocal max_queue_depth
            while len(futures) < pending_limit:
                try:
                    file_path = next(file_iterator)
                except StopIteration:
                    return
                futures[pool.submit(_import_one, file_path)] = file_path
            max_queue_depth = max(max_queue_depth, len(futures))

        try:
            with persist_context:
                submit_until_full()
                while futures:
                    done, _ = wait(futures, return_when=FIRST_COMPLETED)
                    for future in done:
                        futures.pop(future)
                        if future.cancelled():
                            continue
                        status, detail, asset = future.result()
                        processed += 1
                        if status == "imported":
                            imported += 1
                            if len(details) < 200:
                                details.append(detail)
                            if asset is not None:
                                assets.append(asset)
                                if len(assets) >= 1000:
                                    flush_assets()
                            mapping = detail.get("name_mapping")
                            if mapping is not None:
                                name_mapping_count += 1
                                if len(name_mappings) < 20:
                                    name_mappings.append(mapping)
                                if len(name_mapping_samples) < 5:
                                    name_mapping_samples.append(mapping)
                        elif status == "skipped":
                            skipped += 1
                        elif status == "failed":
                            failed += 1
                            if len(details) < 200:
                                details.append(detail)
                        else:  # cancelled
                            cancelled = True

                        if progress_callback and total > 0:
                            progress_callback(
                                "import",
                                processed / total,
                                f"处理: {Path(detail['path']).name}",
                            )

                    if cancelled or (cancel_check and cancel_check()):
                        cancelled = True
                        for future in futures:
                            future.cancel()
                    else:
                        submit_until_full()
                    if len(assets) >= 1000:
                        flush_assets()
        finally:
            # 等待已开始的文件操作收敛，避免数据库批量登记先于复制任务结束。
            pool.shutdown(wait=True, cancel_futures=True)
            flush_cache = getattr(
                self.checksum_service, "flush_pending_persistent_cache", None
            )
            if callable(flush_cache):
                flush_cache()

        flush_assets()
        if byte_progress_callback is not None and total_bytes > 0:
            remaining = total_bytes - byte_state["done"]
            if remaining > 0:
                _report_bytes(remaining)
            if byte_state["done"] < total_bytes:
                elapsed_all = max(0.001, time.perf_counter() - started_at)
                byte_progress_callback(
                    total_bytes,
                    total_bytes,
                    (total_bytes / (1024 * 1024)) / elapsed_all,
                )
        elapsed_seconds = max(0.001, time.perf_counter() - started_at)
        throughput_mbps = (total_bytes / (1024 * 1024)) / elapsed_seconds

        result = {
            "total": total,
            "imported": imported,
            "skipped": skipped,
            "failed": failed,
            "cancelled": cancelled,
            "details": details,
            "name_mappings": name_mappings,
            "name_mapping_count": name_mapping_count,
            "metadata_queued": metadata_queued,
            "metrics": {
                "elapsed_seconds": round(elapsed_seconds, 4),
                "total_bytes": total_bytes,
                "throughput_mbps": round(throughput_mbps, 2),
                "queue_depth_max": max_queue_depth,
                "worker_count": worker_count,
                "persistence_mode": effective_persistence,
                "metadata_mode": effective_metadata_mode,
            },
        }

        # 操作审计：记录本次导入结果（失败不影响导入本身）
        try:
            self.db_service.record_operation(
                "导入素材",
                f"共 {total} 个，成功 {imported}，跳过 {skipped}，失败 {failed}"
                + (
                    f"，文件名映射 {name_mapping_count} 个"
                    if name_mapping_count
                    else ""
                )
                + ("，已取消" if cancelled else ""),
                project_id=project_id,
                status="error" if failed else "success",
            )
        except Exception as e:
            logger.warning(f"记录导入操作日志失败: {e}")

        logger.info(
            f"导入完成: 共 {total} 个, 成功 {imported} 个, 跳过 {skipped} 个, 失败 {failed} 个, 取消: {cancelled}"
        )
        if name_mapping_count:
            logger.warning(
                f"导入文件名跨平台映射 {name_mapping_count} 个，示例: {name_mapping_samples}"
            )
        self.db_service.optimize_after_bulk_write()
        return result

    def _create_asset(
        self,
        project_id: str,
        file_path: str,
        compute_checksum: bool = True,
        is_working_copy: bool = False,
        original_path: str = "",
        read_metadata: bool = True,
        log_id: str | None = None,
        scene: str = "",
        shot: str = "",
        cancel_check: Callable[[], bool] | None = None,
        checksum_override: str | None = None,
        metadata_mode: str | None = None,
        metadata_timeout: float | None = None,
        metadata_timeout_callback: Callable[[str, str, str], None] | None = None,
    ) -> MediaAsset:
        """
        创建素材资产对象

        Args:
            project_id: 项目ID
            file_path: 文件路径
            compute_checksum: 是否计算校验和
            is_working_copy: 是否工作副本
            original_path: 原始路径
            read_metadata: 是否读取元数据
            log_id: 关联的拍摄日志ID
            scene: 场景号
            shot: 镜头号
            cancel_check: 取消检查回调（透传给校验和计算，返回 True 时中断）
            metadata_mode: fast（仅文件信息）/ standard / full
            metadata_timeout: 元数据读取超时（秒）
            metadata_timeout_callback: 超时后入队回调 (asset_id, path, asset_type)

        Returns:
            MediaAsset 对象
        """
        path = Path(file_path)
        stat = path.stat()
        asset_type = self.classify_media_type(file_path)
        asset_id = str(uuid.uuid4())
        effective_metadata_mode = metadata_mode or config.import_metadata_mode

        checksum_value = ""
        if compute_checksum and checksum_override is not None:
            checksum_value = checksum_override
        elif compute_checksum:
            checksum = self.checksum_service.compute_file_checksum(
                file_path, ChecksumAlgorithm.XXHASH64, cancel_check=cancel_check
            )
            checksum_value = checksum.hash_value

        # 元数据默认值
        width = 0
        height = 0
        duration_seconds = 0.0
        lens_model = ""
        focal_length = ""
        date_taken = None
        camera_make = ""
        camera_model = ""
        video_metadata = ""
        timeout = (
            config.metadata_read_timeout_seconds
            if metadata_timeout is None
            else metadata_timeout
        )
        should_read_metadata = read_metadata and effective_metadata_mode != "fast"

        # 图片/RAW 读取 EXIF
        if should_read_metadata and asset_type in (AssetType.IMAGE, AssetType.RAW):
            try:
                meta = (
                    self.metadata_service.read_metadata_with_timeout(file_path, timeout)
                    if timeout > 0
                    else self.metadata_service.read_metadata(file_path)
                )
                width = meta.width or 0
                height = meta.height or 0
                lens_model = meta.lens_model or ""
                focal_length = meta.focal_length or ""
                date_taken = meta.date_taken
                camera_make = meta.camera_make or ""
                camera_model = meta.camera_model or ""
            except TimeoutError:
                if metadata_timeout_callback is not None:
                    metadata_timeout_callback(asset_id, file_path, asset_type.value)
            except Exception as e:
                logger.debug(f"读取元数据失败 {file_path}: {e}")

        # 视频读取元数据
        if should_read_metadata and asset_type == AssetType.VIDEO:
            try:
                vm = (
                    self.metadata_service.read_video_metadata_with_timeout(
                        file_path, timeout
                    )
                    if timeout > 0
                    else self.metadata_service.read_video_metadata(file_path)
                )
                width = vm.width or 0
                height = vm.height or 0
                duration_seconds = vm.duration_seconds or 0.0
                video_metadata = json.dumps(
                    {
                        "codec": vm.codec,
                        "frame_rate": vm.frame_rate,
                        "bit_rate": vm.bit_rate,
                        "audio_codec": vm.audio_codec,
                        "audio_sample_rate": vm.audio_sample_rate,
                    }
                )
            except TimeoutError:
                if metadata_timeout_callback is not None:
                    metadata_timeout_callback(asset_id, file_path, asset_type.value)
            except Exception as e:
                logger.debug(f"读取视频元数据失败 {file_path}: {e}")

        asset = MediaAsset(
            asset_id=asset_id,
            project_id=project_id,
            file_path=normalize_path(str(path)),
            file_name=path.name,
            file_size=stat.st_size,
            file_type=path.suffix.lower(),
            asset_type=asset_type.value,
            checksum_algorithm=ChecksumAlgorithm.XXHASH64.value,
            checksum_value=checksum_value,
            scene=scene,
            shot=shot,
            log_id=log_id,
            is_working_copy=is_working_copy,
            original_path=original_path,
            date_imported=now_local(),
            date_taken=date_taken,
            camera_make=camera_make,
            camera_model=camera_model,
            width=width,
            height=height,
            duration_seconds=duration_seconds,
            lens_model=lens_model,
            focal_length=focal_length,
            video_metadata=video_metadata,
        )

        return asset

    def _copy_to_workspace(
        self, source_path: Path, workspace_dir: str, *, source_root: str | None = None
    ) -> Path:
        """Compatibility wrapper returning only the copied file path."""
        dest_path, _checksum = self._copy_to_workspace_with_checksum(
            source_path,
            workspace_dir,
            source_root=source_root,
            compute_checksum=False,
        )
        return dest_path

    def _copy_to_workspace_with_checksum(
        self,
        source_path: Path,
        workspace_dir: str,
        *,
        source_root: str | None = None,
        compute_checksum: bool = True,
        persistence_mode: str | None = None,
        progress_callback: Callable[[float], None] | None = None,
    ):
        """
        复制文件到工作区目标目录。

        注意：workspace_dir 由调用方构造为「完整目标目录」（已含项目名子文件夹，
        如 <ws.path>/<项目名>/）。本方法只负责把源文件复制进去，不再拼接项目名，
        避免调用方与这里重复拼接导致 <ws>/<项目>/<项目>/file 的嵌套问题。

        Args:
            source_path: 源文件路径
            workspace_dir: 完整目标目录（调用方已含项目名）

        Returns:
            目标文件路径
        """
        workspace = Path(workspace_dir)
        if source_root:
            try:
                relative_parent = source_path.relative_to(Path(source_root)).parent
                if relative_parent != Path(".") and ".." not in relative_parent.parts:
                    workspace = workspace / relative_parent
            except ValueError:
                pass
        dest_name = sanitize_filename(source_path.name)
        with self._copy_lock:
            # 锁内完成选名（Windows 非法/保留名先映射，冲突自动追加序号），
            # 避免并发导入同目录时唯一命名竞态
            workspace.mkdir(parents=True, exist_ok=True)
            if sys.platform == "darwin":
                apply_macos_storage_exclusions(
                    workspace, exclude_backup=False, prevent_spotlight=True
                )
            dest = reserve_copy_path(workspace, dest_name)
        try:
            with tempfile.NamedTemporaryFile(
                dir=workspace, prefix=".dit-workspace-", delete=False
            ) as temporary_file:
                staging = Path(temporary_file.name)
            source_checksum, errors = self._copy_or_clone(
                source_path,
                staging,
                compute_checksum=compute_checksum,
                persistence_mode=persistence_mode or config.import_persistence_mode,
                progress_callback=progress_callback,
            )
            if errors.get(str(staging)):
                raise OSError(errors[str(staging)])
            # macOS 保留 ACL / 资源分支 / Finder 标签 / 创建时间；
            # 其他平台回退 copystat 并补充扩展属性。
            copy_file_metadata(source_path, staging)
            staging.replace(dest)
            # 保留源文件时间及权限属性，并补当前用户写权限，
            # 避免工作区副本后续重命名/删除失败。
            ensure_user_writable(dest)
            if source_checksum is not None:
                self.checksum_service.remember_checksum_for_path(
                    source_checksum, str(dest)
                )
        except Exception:
            # 拷贝失败时清理占位/半成品文件
            try:
                dest.unlink(missing_ok=True)
                if "staging" in locals():
                    staging.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        logger.debug(f"复制到工作区: {source_path} -> {dest}")
        return dest, source_checksum

    def _copy_or_clone(
        self,
        source_path: Path,
        staging: Path,
        *,
        compute_checksum: bool = True,
        persistence_mode: str = "standard",
        progress_callback: Callable[[float], None] | None = None,
    ):
        """Use APFS clonefile when available, then fall back to streamed copying."""
        if sys.platform == "darwin":
            try:
                import ctypes

                staging.unlink(missing_ok=True)
                libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
                clonefile = libc.clonefile
                clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
                clonefile.restype = ctypes.c_int
                if clonefile(os.fsencode(source_path), os.fsencode(staging), 0) == 0:
                    if progress_callback is not None:
                        progress_callback(1.0)
                    checksum = (
                        self.checksum_service.compute_file_checksum(
                            str(source_path),
                            ChecksumAlgorithm.XXHASH64,
                            progress_callback=progress_callback,
                        )
                        if compute_checksum
                        else None
                    )
                    return checksum, {}
            except (OSError, AttributeError, ValueError):
                pass

        def _target_progress(_destination: str, fraction: float) -> None:
            if progress_callback is not None:
                progress_callback(fraction)

        return self.checksum_service.copy_file_with_checksum_to_targets(
            str(source_path),
            [str(staging)],
            ChecksumAlgorithm.XXHASH64,
            progress_callback=_target_progress if progress_callback else None,
            persistence_mode=persistence_mode,
        )

    def copy_asset_to_workspace(
        self, asset_id: str, workspace_dir: str
    ) -> MediaAsset | None:
        """
        将现有素材复制为工作副本

        Args:
            asset_id: 素材ID
            workspace_dir: 工作区目录

        Returns:
            更新后的素材对象，失败返回None
        """
        asset = self.db_service.get_media_asset(asset_id)
        if not asset:
            logger.warning(f"素材不存在: {asset_id}")
            return None

        if asset.is_working_copy:
            logger.info(f"已经是工作副本: {asset_id}")
            return asset

        try:
            source_path = Path(asset.file_path)
            dest_path, _checksum = self._copy_to_workspace_with_checksum(
                source_path, workspace_dir, compute_checksum=bool(asset.checksum_value)
            )

            self.db_service.update_media_asset(
                asset_id,
                file_path=str(dest_path),
                file_name=dest_path.name,
                is_working_copy=True,
                original_path=asset.file_path,
            )

            return self.db_service.get_media_asset(asset_id)

        except Exception as e:
            logger.error(f"复制到工作区失败 {asset_id}: {e}")
            return None

    def get_supported_extensions(self) -> dict[str, list[str]]:
        """
        获取支持的文件扩展名

        Returns:
            按类型分组的扩展名列表
        """
        return {
            "image": config.image_extensions,
            "video": config.video_extensions,
            "raw": config.raw_extensions,
            "audio": config.audio_extensions,
        }
