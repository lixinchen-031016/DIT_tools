"""校验和计算服务 - 支持MD5和XXHash64"""

import hashlib
import os
import queue
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path

import xxhash

from DITWorkstation.App import config
from DITWorkstation.Models import ChecksumAlgorithm, FileChecksum
from DITWorkstation.Services.transfer_coordinator import DEVICE_QUOTAS
from DITWorkstation.Utils import logger


class ChecksumService:
    """校验和计算服务"""

    def __init__(
        self,
        buffer_size: int | None = None,
        cache_size: int | None = None,
        db_service=None,
        persistent_cache_size: int | None = None,
    ):
        self.buffer_size = buffer_size or config.checksum_buffer_size
        self._max_cache_size = (
            config.checksum_cache_size if cache_size is None else cache_size
        )
        if not isinstance(self._max_cache_size, int) or isinstance(
            self._max_cache_size, bool
        ):
            raise TypeError("cache_size 必须是正整数")
        if self._max_cache_size <= 0:
            raise ValueError("cache_size 必须是正整数")
        self._cache: OrderedDict[str, FileChecksum] = OrderedDict()
        self._cache_lock = threading.Lock()
        self._db_service = db_service
        self._persistent_cache_size = (
            config.checksum_persistent_cache_size
            if persistent_cache_size is None
            else persistent_cache_size
        )
        if (
            not isinstance(self._persistent_cache_size, int)
            or self._persistent_cache_size <= 0
        ):
            raise ValueError("persistent_cache_size 必须是正整数")
        self._pending_persistent: dict[tuple, tuple] = {}
        self._pending_persistent_lock = threading.Lock()
        self._defer_persist_depth = 0
        self._defer_persist_lock = threading.Lock()
        self._flush_batch_size = max(1, int(config.checksum_cache_flush_batch))
        self._flush_stop = threading.Event()
        self._flush_thread: threading.Thread | None = None
        self._standard_fsync_lock = threading.Lock()
        self._last_standard_fsync = 0.0

    # ===== 持久化缓存批量后台写入 =====

    @contextmanager
    def defer_persistent_cache(self):
        """在批量操作期间暂存缓存写入，由后台线程按批刷盘。"""
        with self._defer_persist_lock:
            self._defer_persist_depth += 1
        try:
            yield
        finally:
            with self._defer_persist_lock:
                self._defer_persist_depth = max(0, self._defer_persist_depth - 1)

    def _is_persisting_deferred(self) -> bool:
        with self._defer_persist_lock:
            return self._defer_persist_depth > 0

    def _ensure_flush_thread(self) -> None:
        if self._flush_thread is not None and self._flush_thread.is_alive():
            return
        self._flush_stop.clear()
        self._flush_thread = threading.Thread(
            target=self._flush_loop, name="dit-checksum-cache-writer", daemon=True
        )
        self._flush_thread.start()

    def _flush_loop(self) -> None:
        while not self._flush_stop.wait(0.5):
            if self._pending_persistent:
                self.flush_pending_persistent_cache()

    def flush_pending_persistent_cache(self) -> int:
        """把暂存的持久化缓存写入批量刷到数据库，返回写入条数。"""
        if self._db_service is None:
            with self._pending_persistent_lock:
                self._pending_persistent.clear()
            return 0
        with self._pending_persistent_lock:
            if not self._pending_persistent:
                return 0
            entries = list(self._pending_persistent.values())
            self._pending_persistent.clear()
        try:
            put_many = getattr(self._db_service, "put_checksum_cache_many", None)
            if callable(put_many):
                from typing import cast

                typed_put_many = cast(Callable[..., int], put_many)
                return int(typed_put_many(entries, limit=self._persistent_cache_size))
            for path, size, mtime_ns, algorithm, hash_value in entries:
                self._db_service.put_checksum_cache(
                    path,
                    size,
                    mtime_ns,
                    algorithm,
                    hash_value,
                    limit=self._persistent_cache_size,
                )
            return len(entries)
        except Exception as exc:
            logger.debug(f"批量写入持久化校验和缓存失败: {exc}")
            return 0

    def close(self) -> None:
        """停止后台写线程并刷盘（测试/退出时调用）。"""
        self._flush_stop.set()
        thread = self._flush_thread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=1)
        self._flush_thread = None
        self.flush_pending_persistent_cache()

    @staticmethod
    def _normalize_persistence_mode(
        persistence_mode: str | None, fsync: bool = True
    ) -> str:
        if persistence_mode in ("fast", "standard", "strict"):
            return persistence_mode
        if persistence_mode is not None:
            raise ValueError(f"不支持的持久化档位: {persistence_mode}")
        return "strict" if fsync else "fast"

    def _should_fsync_now(self, persistence_mode: str) -> bool:
        if persistence_mode == "fast":
            return False
        if persistence_mode == "strict":
            return True
        # standard：周期刷盘，避免逐文件 fsync 拖慢 TB 级拷贝
        now = time.monotonic()
        with self._standard_fsync_lock:
            if now - self._last_standard_fsync >= 2.0:
                self._last_standard_fsync = now
                return True
        return False

    @staticmethod
    def _cache_key(
        file_path: str, file_size: int, mtime_ns: int, algorithm: ChecksumAlgorithm
    ) -> str:
        return f"{file_path}_{file_size}_{mtime_ns}_{algorithm.value}"

    def _load_persistent(
        self, path: Path, file_size: int, mtime_ns: int, algorithm: ChecksumAlgorithm
    ) -> FileChecksum | None:
        if self._db_service is None:
            return None
        try:
            hash_value = self._db_service.get_checksum_cache(
                str(path),
                file_size,
                mtime_ns,
                algorithm.value,
            )
        except Exception as exc:
            logger.debug(f"读取持久化校验和缓存失败: {exc}")
            return None
        if not hash_value:
            return None
        return FileChecksum(
            file_path=str(path),
            algorithm=algorithm,
            hash_value=hash_value,
            file_size=file_size,
            mtime_ns=mtime_ns,
        )

    def _remember(
        self, checksum: FileChecksum, *, defer_persist: bool | None = None
    ) -> None:
        key = self._cache_key(
            checksum.file_path,
            checksum.file_size,
            checksum.mtime_ns,
            checksum.algorithm,
        )
        with self._cache_lock:
            self._cache[key] = checksum
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_cache_size:
                self._cache.popitem(last=False)
        if self._db_service is not None:
            should_defer = (
                self._is_persisting_deferred()
                if defer_persist is None
                else defer_persist
            )
            if should_defer:
                entry_key = (
                    checksum.file_path,
                    checksum.file_size,
                    checksum.mtime_ns,
                    checksum.algorithm.value,
                )
                with self._pending_persistent_lock:
                    self._pending_persistent[entry_key] = (
                        *entry_key,
                        checksum.hash_value,
                    )
                    pending_count = len(self._pending_persistent)
                if pending_count >= self._flush_batch_size:
                    self.flush_pending_persistent_cache()
                else:
                    self._ensure_flush_thread()
                return
            try:
                self._db_service.put_checksum_cache(
                    checksum.file_path,
                    checksum.file_size,
                    checksum.mtime_ns,
                    checksum.algorithm.value,
                    checksum.hash_value,
                    limit=self._persistent_cache_size,
                )
            except Exception as exc:
                logger.debug(f"写入持久化校验和缓存失败: {exc}")

    def remember_checksum_for_path(
        self, checksum: FileChecksum, file_path: str
    ) -> FileChecksum:
        """将已独立校验的内容摘要绑定到另一份同内容文件的身份。"""
        path = Path(file_path)
        stat = path.stat()
        remembered = FileChecksum(
            file_path=str(path),
            algorithm=checksum.algorithm,
            hash_value=checksum.hash_value,
            file_size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
        )
        self._remember(remembered)
        return remembered

    def compute_file_checksum(
        self,
        file_path: str,
        algorithm: ChecksumAlgorithm = ChecksumAlgorithm.XXHASH64,
        progress_callback: Callable[[float], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> FileChecksum:
        """
        计算文件校验和

        Args:
            file_path: 文件路径
            algorithm: 校验和算法
            progress_callback: 进度回调 (0.0 ~ 1.0)
            cancel_check: 取消检查回调，返回 True 时中断计算（抛 InterruptedError）

        Returns:
            FileChecksum 对象
        """
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"文件不存在: {file_path}")

        stat = path.stat()
        file_size = stat.st_size
        mtime_ns = stat.st_mtime_ns
        # 缓存键含修改时间：同尺寸但内容变更的文件不会命中过期哈希
        file_key = self._cache_key(str(path), file_size, mtime_ns, algorithm)

        with self._cache_lock:
            cached = self._cache.get(file_key)
            if cached is not None:
                if self._is_cache_valid(cached, path):
                    self._cache.move_to_end(file_key)
                    logger.debug(f"使用缓存的校验和: {file_path}")
                    return cached
                self._cache.pop(file_key, None)

        persistent = self._load_persistent(path, file_size, mtime_ns, algorithm)
        if persistent is not None:
            self._remember(persistent)
            logger.debug(f"使用持久化缓存的校验和: {file_path}")
            return persistent

        hash_value = self._compute_hash(
            path, algorithm, file_size, progress_callback, cancel_check
        )

        checksum = FileChecksum(
            file_path=str(path),
            algorithm=algorithm,
            hash_value=hash_value,
            file_size=file_size,
            mtime_ns=mtime_ns,
        )

        self._remember(checksum)

        return checksum

    def _uncached_checksum(
        self,
        file_path: str,
        algorithm: ChecksumAlgorithm = ChecksumAlgorithm.XXHASH64,
        progress_callback: Callable[[float], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> FileChecksum:
        """绕过缓存读取文件真实内容并计算校验和（结果写回缓存）。"""
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"文件不存在: {file_path}")
        stat = path.stat()
        hash_value = self._compute_hash(
            path, algorithm, stat.st_size, progress_callback, cancel_check
        )
        checksum = FileChecksum(
            file_path=str(path),
            algorithm=algorithm,
            hash_value=hash_value,
            file_size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
        )
        self._remember(checksum)
        return checksum

    def compute_file_checksum_fresh(
        self,
        file_path: str,
        algorithm: ChecksumAlgorithm = ChecksumAlgorithm.XXHASH64,
        cancel_check: Callable[[], bool] | None = None,
        progress_callback: Callable[[float], None] | None = None,
    ) -> FileChecksum:
        """强制重读文件计算校验和（绕过内存/持久化缓存）。

        用途：拷贝完成后的源文件复读校验、完整性验证——缓存命中的哈希
        来自更早的一次读盘，无法发现内容变化/劣化。
        结果仍写回缓存（mtime 未变时覆盖为最新值，语义一致）。
        """
        return self._uncached_checksum(
            file_path, algorithm, progress_callback, cancel_check
        )

    def _is_cache_valid(self, cached: FileChecksum, path: Path) -> bool:
        """检查缓存是否有效：文件大小与修改时间均一致才视为有效。

        仅比对 size 会在「内容变更但尺寸不变」时返回过期哈希（如视频重编码、
        工作副本被覆盖），故加入 mtime_ns 双重校验。
        """
        try:
            stat = path.stat()
            return (
                cached.file_size == stat.st_size and cached.mtime_ns == stat.st_mtime_ns
            )
        except (OSError, ValueError):
            return False

    def _compute_hash(
        self,
        path: Path,
        algorithm: ChecksumAlgorithm,
        file_size: int,
        progress_callback: Callable[[float], None] | None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> str:
        with DEVICE_QUOTAS.acquire([path], cancel_check=cancel_check):
            return self._compute_hash_unlocked(
                path, algorithm, file_size, progress_callback, cancel_check
            )

    def _compute_hash_unlocked(
        self,
        path: Path,
        algorithm: ChecksumAlgorithm,
        file_size: int,
        progress_callback: Callable[[float], None] | None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> str:
        """内部哈希计算"""
        if algorithm == ChecksumAlgorithm.XXHASH64:
            hasher = xxhash.xxh64()
        else:
            hasher = hashlib.md5()

        bytes_read = 0
        with open(path, "rb") as f:
            if sys.platform == "darwin" and file_size >= 1024**3:
                try:
                    import fcntl

                    fcntl.fcntl(f.fileno(), getattr(fcntl, "F_NOCACHE", 48), 1)
                except (OSError, AttributeError):
                    pass
            while True:
                if cancel_check and cancel_check():
                    raise InterruptedError("操作已取消")
                chunk = f.read(self.buffer_size)
                if not chunk:
                    break
                hasher.update(chunk)
                bytes_read += len(chunk)
                if progress_callback and file_size > 0:
                    progress_callback(bytes_read / file_size)

        return hasher.hexdigest()

    def copy_file_with_checksum(
        self,
        src_path: str,
        dest_path: str,
        algorithm: ChecksumAlgorithm = ChecksumAlgorithm.XXHASH64,
        progress_callback: Callable[[float], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        persistence_mode: str | None = None,
        remember: bool = True,
    ) -> FileChecksum:
        mode = self._normalize_persistence_mode(persistence_mode)
        with DEVICE_QUOTAS.acquire([src_path, dest_path], cancel_check=cancel_check):
            return self._copy_file_with_checksum_unlocked(
                src_path,
                dest_path,
                algorithm,
                progress_callback,
                cancel_check,
                mode,
                remember,
            )

    def _copy_file_with_checksum_unlocked(
        self,
        src_path: str,
        dest_path: str,
        algorithm: ChecksumAlgorithm = ChecksumAlgorithm.XXHASH64,
        progress_callback: Callable[[float], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        persistence_mode: str = "strict",
        remember: bool = True,
    ) -> FileChecksum:
        """边拷贝边计算源文件校验和（单次读盘）。

        相比「先 compute_file_checksum 再逐块拷贝」少一次源文件全量读取，
        对备份 / RAW 提取这类大文件场景可显著降低 IO 开销。

        Args:
            src_path: 源文件路径
            dest_path: 目标文件路径
            algorithm: 校验和算法
            progress_callback: 进度回调 (0.0 ~ 1.0)
            cancel_check: 取消检查回调，返回 True 时中断（抛 InterruptedError）

        Returns:
            源文件的校验和信息（dest 已完整写入）
        """
        src = Path(src_path)
        dest = Path(dest_path)
        if not src.exists():
            raise FileNotFoundError(f"文件不存在: {src_path}")

        stat = src.stat()
        file_size = stat.st_size
        if algorithm == ChecksumAlgorithm.XXHASH64:
            hasher = xxhash.xxh64()
        else:
            hasher = hashlib.md5()

        bytes_read = 0
        with open(src, "rb") as fsrc, open(dest, "wb") as fdst:
            while True:
                if cancel_check and cancel_check():
                    raise InterruptedError("操作已取消")
                chunk = fsrc.read(self.buffer_size)
                if not chunk:
                    break
                hasher.update(chunk)
                fdst.write(chunk)
                bytes_read += len(chunk)
                if progress_callback and file_size > 0:
                    progress_callback(bytes_read / file_size)
            fdst.flush()
            if self._should_fsync_now(persistence_mode):
                os.fsync(fdst.fileno())

        checksum = FileChecksum(
            file_path=str(src),
            algorithm=algorithm,
            hash_value=hasher.hexdigest(),
            file_size=file_size,
            mtime_ns=stat.st_mtime_ns,
        )
        if remember:
            self._remember(checksum)
        return checksum

    def copy_file_with_checksum_to_targets(
        self,
        src_path: str,
        destinations: list[str],
        algorithm: ChecksumAlgorithm = ChecksumAlgorithm.XXHASH64,
        progress_callback: Callable[[str, float], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        queue_depth: int = 4,
        fsync: bool = True,
        persistence_mode: str | None = None,
        remember: bool = True,
    ) -> tuple[FileChecksum, dict[str, str | None]]:
        mode = self._normalize_persistence_mode(persistence_mode, fsync)
        with DEVICE_QUOTAS.acquire(
            [src_path, *destinations], cancel_check=cancel_check
        ):
            return self._copy_file_with_checksum_to_targets_unlocked(
                src_path,
                destinations,
                algorithm,
                progress_callback,
                cancel_check,
                queue_depth,
                mode,
                remember,
            )

    def _copy_file_with_checksum_to_targets_unlocked(
        self,
        src_path: str,
        destinations: list[str],
        algorithm: ChecksumAlgorithm = ChecksumAlgorithm.XXHASH64,
        progress_callback: Callable[[str, float], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        queue_depth: int = 4,
        persistence_mode: str = "strict",
        remember: bool = True,
    ) -> tuple[FileChecksum, dict[str, str | None]]:
        """从源文件读取一次并向有界目标队列分发相同数据块。"""
        source = Path(src_path)
        if not source.is_file():
            raise FileNotFoundError(f"文件不存在: {src_path}")
        if algorithm == ChecksumAlgorithm.XXHASH64:
            hasher = xxhash.xxh64()
        else:
            hasher = hashlib.md5()

        target_queues = {
            destination: queue.Queue[bytes | None](maxsize=max(1, queue_depth))
            for destination in destinations
        }
        errors: dict[str, str | None] = dict.fromkeys(destinations)
        error_lock = threading.Lock()

        def write_target(destination: str, chunks: queue.Queue) -> None:
            try:
                with open(destination, "wb") as output:
                    failed = False
                    while True:
                        chunk = chunks.get()
                        if chunk is None:
                            break
                        if failed:
                            continue
                        try:
                            view = memoryview(chunk)
                            while view:
                                written = output.write(view)
                                if written is None or written <= 0:
                                    raise OSError("目标文件写入未取得进展")
                                view = view[written:]
                        except OSError as exc:
                            with error_lock:
                                errors[destination] = str(exc)
                            failed = True
                    if not failed:
                        output.flush()
                        if self._should_fsync_now(persistence_mode):
                            os.fsync(output.fileno())
            except OSError as exc:
                with error_lock:
                    errors[destination] = str(exc)
                while chunks.get() is not None:
                    pass

        workers = [
            threading.Thread(
                target=write_target,
                args=(destination, target_queues[destination]),
                name=f"dit-copy-{index}",
                daemon=True,
            )
            for index, destination in enumerate(destinations)
        ]
        for worker in workers:
            worker.start()

        source_error: BaseException | None = None
        bytes_read = 0
        try:
            with source.open("rb") as input_file:
                before = os.fstat(input_file.fileno())
                while True:
                    if cancel_check and cancel_check():
                        raise InterruptedError("操作已取消")
                    chunk = input_file.read(self.buffer_size)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    bytes_read += len(chunk)
                    for destination, chunks in target_queues.items():
                        while errors[destination] is None:
                            if cancel_check and cancel_check():
                                raise InterruptedError("操作已取消")
                            try:
                                chunks.put(chunk, timeout=0.1)
                                break
                            except queue.Full:
                                continue
                        if progress_callback:
                            progress_callback(
                                destination,
                                min(1.0, bytes_read / before.st_size)
                                if before.st_size
                                else 1.0,
                            )
                after = os.fstat(input_file.fileno())
            current = source.stat()
            if (
                bytes_read != before.st_size
                or before.st_dev != after.st_dev
                or before.st_ino != after.st_ino
                or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
                or current.st_dev != before.st_dev
                or current.st_ino != before.st_ino
                or current.st_size != before.st_size
                or current.st_mtime_ns != before.st_mtime_ns
            ):
                raise OSError(f"源文件在传输期间发生变化: {src_path}")
        except BaseException as exc:
            source_error = exc
        finally:
            for chunks in target_queues.values():
                chunks.put(None)
            for worker in workers:
                worker.join()

        if source_error is not None:
            raise source_error
        checksum = FileChecksum(
            file_path=str(source),
            algorithm=algorithm,
            hash_value=hasher.hexdigest(),
            file_size=bytes_read,
            mtime_ns=before.st_mtime_ns,
        )
        if remember:
            self._remember(checksum)
        return checksum, errors

    def verify_file(
        self,
        file_path: str,
        expected_hash: str,
        algorithm: ChecksumAlgorithm = ChecksumAlgorithm.XXHASH64,
        progress_callback: Callable[[float], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> bool:
        """
        验证文件完整性

        Args:
            file_path: 文件路径
            expected_hash: 期望的哈希值
            algorithm: 校验和算法
            progress_callback: 进度回调

        Returns:
            验证是否通过
        """
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"文件不存在: {file_path}")

        # 完整性验证必须读取真实内容：Windows/FAT 等文件系统的 mtime 粒度
        # 可能较粗，同尺寸就地修改后 size+mtime 缓存键可能仍然命中，
        # 使用缓存会漏报损坏。
        computed = self._uncached_checksum(
            str(path), algorithm, progress_callback, cancel_check
        )
        return computed.hash_value == expected_hash

    def verify_files_batch(
        self,
        file_pairs: list[tuple[str, str]],
        algorithm: ChecksumAlgorithm = ChecksumAlgorithm.XXHASH64,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> list[dict]:
        """
        批量验证文件完整性

        Args:
            file_pairs: [(源文件路径, 目标文件路径)] 列表
            algorithm: 校验和算法
            progress_callback: 进度回调 (当前, 总数, 消息)

        Returns:
            验证结果列表 [{"source", "target", "verified", "error"}]
        """
        total = len(file_pairs)

        def verify_pair(
            index: int, source_path: str, target_path: str
        ) -> tuple[int, dict]:
            try:
                # 批量验证同样是完整性判定，必须绕过缓存读取真实内容
                source_checksum = self._uncached_checksum(source_path, algorithm)
                target_checksum = self._uncached_checksum(target_path, algorithm)
                verified = source_checksum.hash_value == target_checksum.hash_value
                return index, {
                    "source": source_path,
                    "target": target_path,
                    "verified": verified,
                    "error": None,
                }
            except Exception as e:
                logger.error(f"批量验证失败 {source_path} -> {target_path}: {e}")
                return index, {
                    "source": source_path,
                    "target": target_path,
                    "verified": False,
                    "error": str(e),
                }

        results: list[dict | None] = [None] * total
        processed = 0
        worker_count = min(4, max(1, total))
        batch_size = worker_count * 2
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            for start in range(0, total, batch_size):
                batch = file_pairs[start : start + batch_size]
                futures = {
                    executor.submit(verify_pair, start + offset, source, target): source
                    for offset, (source, target) in enumerate(batch)
                }
                for future in as_completed(futures):
                    index, result = future.result()
                    results[index] = result
                    processed += 1
                    if progress_callback:
                        progress_callback(
                            processed,
                            total,
                            f"验证: {Path(result['source']).name}",
                        )

        return [result for result in results if result is not None]

    def compute_string_checksum(
        self, data: str, algorithm: ChecksumAlgorithm = ChecksumAlgorithm.XXHASH64
    ) -> str:
        """计算字符串校验和"""
        if algorithm == ChecksumAlgorithm.XXHASH64:
            return xxhash.xxh64(data.encode()).hexdigest()
        else:
            return hashlib.md5(data.encode()).hexdigest()

    def compute_checksum_for_stream(
        self,
        stream,
        algorithm: ChecksumAlgorithm = ChecksumAlgorithm.XXHASH64,
        total_size: int = 0,
        progress_callback: Callable[[float], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> str:
        """
        从流中计算校验和

        Args:
            stream: 文件流对象
            algorithm: 校验和算法
            total_size: 总大小（用于进度计算）
            progress_callback: 进度回调

        Returns:
            校验和值
        """
        if algorithm == ChecksumAlgorithm.XXHASH64:
            hasher = xxhash.xxh64()
        else:
            hasher = hashlib.md5()

        bytes_read = 0
        while True:
            if cancel_check and cancel_check():
                raise InterruptedError("操作已取消")
            chunk = stream.read(self.buffer_size)
            if not chunk:
                break
            hasher.update(chunk)
            bytes_read += len(chunk)
            if progress_callback and total_size > 0:
                progress_callback(bytes_read / total_size)

        return hasher.hexdigest()

    def clear_cache(self):
        """清空校验和缓存"""
        with self._cache_lock:
            self._cache.clear()
        if self._db_service is not None:
            self._db_service.clear_checksum_cache()
        logger.info("校验和缓存已清空")

    def cache_size(self) -> int:
        """返回当前内存缓存条数。"""
        with self._cache_lock:
            return len(self._cache)
