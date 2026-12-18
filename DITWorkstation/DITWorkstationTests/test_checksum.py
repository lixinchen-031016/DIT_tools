"""校验和服务测试 - 对应 TR-2.1, TR-2.2"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from DITWorkstation.Models import ChecksumAlgorithm
from DITWorkstation.Services.checksum_service import ChecksumService
from DITWorkstation.Services.database_service import DatabaseService


class TestChecksumService(unittest.TestCase):
    """校验和服务测试"""

    def setUp(self):
        self.service = ChecksumService()
        # 创建临时测试文件
        self.temp_dir = tempfile.mkdtemp()
        self.test_file = os.path.join(self.temp_dir, "test_file.bin")
        # 写入已知内容
        with open(self.test_file, "wb") as f:
            f.write(b"Hello DIT Workstation Test Data 1234567890" * 1000)

    def tearDown(self):
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_xxhash64_checksum(self):
        """TR-2.1: XXHash64校验和计算"""
        checksum = self.service.compute_file_checksum(
            self.test_file, ChecksumAlgorithm.XXHASH64
        )
        self.assertIsNotNone(checksum.hash_value)
        self.assertEqual(len(checksum.hash_value), 16)  # xxhash64 hex length
        self.assertEqual(checksum.algorithm, ChecksumAlgorithm.XXHASH64)
        self.assertGreater(checksum.file_size, 0)

    def test_md5_checksum(self):
        """TR-2.1: MD5校验和计算"""
        checksum = self.service.compute_file_checksum(
            self.test_file, ChecksumAlgorithm.MD5
        )
        self.assertIsNotNone(checksum.hash_value)
        self.assertEqual(len(checksum.hash_value), 32)  # MD5 hex length
        self.assertEqual(checksum.algorithm, ChecksumAlgorithm.MD5)

    def test_checksum_consistency(self):
        """TR-2.1: 同一文件多次计算结果一致"""
        checksum1 = self.service.compute_file_checksum(self.test_file)
        checksum2 = self.service.compute_file_checksum(self.test_file)
        self.assertEqual(checksum1.hash_value, checksum2.hash_value)

    def test_verify_file_success(self):
        """TR-2.1: 文件验证通过"""
        checksum = self.service.compute_file_checksum(self.test_file)
        result = self.service.verify_file(
            self.test_file, checksum.hash_value, checksum.algorithm
        )
        self.assertTrue(result)

    def test_verify_file_corruption(self):
        """TR-2.2: 文件损坏时正确检测"""
        checksum = self.service.compute_file_checksum(self.test_file)

        # 修改文件内容（模拟损坏）
        with open(self.test_file, "r+b") as f:
            f.seek(10)
            f.write(b"CORRUPTED")

        result = self.service.verify_file(
            self.test_file, checksum.hash_value, checksum.algorithm
        )
        self.assertFalse(result)

    def test_verify_file_bypasses_stale_cache(self):
        """size/mtime 未变化时，完整性验证仍必须读取真实内容。

        复现 Windows/FAT 等时间戳粒度较粗的场景：就地修改后恢复 mtime，
        旧实现会命中过期缓存而误判为通过。
        """
        checksum = self.service.compute_file_checksum(self.test_file)
        stat = os.stat(self.test_file)
        with open(self.test_file, "r+b") as f:
            f.seek(10)
            f.write(b"CORRUPTED")
        os.utime(self.test_file, ns=(stat.st_atime_ns, stat.st_mtime_ns))

        result = self.service.verify_file(
            self.test_file, checksum.hash_value, checksum.algorithm
        )
        self.assertFalse(result)

    def test_file_not_found(self):
        """TR-2.2: 文件不存在时抛出异常"""
        with self.assertRaises(FileNotFoundError):
            self.service.compute_file_checksum("/nonexistent/path/file.bin")

    def test_progress_callback(self):
        """进度回调正常工作"""
        progress_values = []

        def callback(p):
            progress_values.append(p)

        self.service.compute_file_checksum(self.test_file, progress_callback=callback)
        self.assertGreater(len(progress_values), 0)
        self.assertLessEqual(progress_values[-1], 1.0)

    def test_cache_invalidated_by_content_change_same_size(self):
        """同尺寸内容变更必须重新计算（mtime 参与缓存键，修复过期哈希）"""
        path = Path(self.test_file)
        original_size = path.stat().st_size
        h1 = self.service.compute_file_checksum(str(path)).hash_value

        # 覆盖为同尺寸但不同内容：旧实现（仅按 size 判缓存）会错误命中 h1
        with open(path, "wb") as f:
            f.write(b"X" * original_size)
        # 确保 mtime 有变化（部分文件系统纳秒精度可能相同）
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

        h2 = self.service.compute_file_checksum(str(path)).hash_value
        self.assertNotEqual(h1, h2)

    def test_cache_recompute_after_mtime_bump_content_same(self):
        """仅修改时间（内容不变）时重新计算但哈希值一致"""
        path = Path(self.test_file)
        h1 = self.service.compute_file_checksum(str(path)).hash_value
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        h2 = self.service.compute_file_checksum(str(path)).hash_value
        self.assertEqual(h1, h2)

    def test_cache_has_capacity_limit(self):
        """缓存达到容量后淘汰最久未使用的条目"""
        service = ChecksumService(cache_size=1)
        second_file = os.path.join(self.temp_dir, "second.bin")
        with open(second_file, "wb") as f:
            f.write(b"second file")

        service.compute_file_checksum(self.test_file)
        self.assertEqual(service.cache_size(), 1)
        service.compute_file_checksum(second_file)
        self.assertEqual(service.cache_size(), 1)

        # 重新计算第一个文件后，第二个文件应成为唯一的最新条目。
        service.compute_file_checksum(self.test_file)
        self.assertEqual(service.cache_size(), 1)

    def test_cache_access_refreshes_lru_order(self):
        """命中缓存会刷新 LRU 顺序，避免活跃条目被淘汰"""
        service = ChecksumService(cache_size=2)
        second_file = os.path.join(self.temp_dir, "second.bin")
        third_file = os.path.join(self.temp_dir, "third.bin")
        for path, content in ((second_file, b"second"), (third_file, b"third")):
            with open(path, "wb") as f:
                f.write(content)

        service.compute_file_checksum(self.test_file)
        service.compute_file_checksum(second_file)
        first = service.compute_file_checksum(self.test_file)
        service.compute_file_checksum(third_file)

        # 第一个文件刚被访问过，应仍命中缓存并返回同一个对象。
        self.assertIs(service.compute_file_checksum(self.test_file), first)

    def test_cache_size_rejects_invalid_capacity(self):
        """缓存容量必须为正整数"""
        with self.assertRaises(ValueError):
            ChecksumService(cache_size=0)
        with self.assertRaises(TypeError):
            ChecksumService(cache_size=True)

    def test_cancel_check_raises_interrupted(self):
        """取消回调返回 True 时中断哈希计算"""
        service = ChecksumService(buffer_size=1024)
        with self.assertRaises(InterruptedError):
            service.compute_file_checksum(self.test_file, cancel_check=lambda: True)

    def test_copy_file_with_checksum(self):
        """边拷贝边哈希：目标内容一致且哈希等于源文件校验和"""
        dest = os.path.join(self.temp_dir, "copy.bin")
        result = self.service.copy_file_with_checksum(self.test_file, dest)

        self.assertEqual(
            result.hash_value,
            self.service.compute_file_checksum(self.test_file).hash_value,
        )
        with open(self.test_file, "rb") as a, open(dest, "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_copy_file_fans_out_to_targets_with_one_source_checksum(self):
        targets = [
            str(Path(self.temp_dir) / "target-a.bin"),
            str(Path(self.temp_dir) / "target-b.bin"),
        ]
        progress_targets = set()

        checksum, errors = self.service.copy_file_with_checksum_to_targets(
            self.test_file,
            targets,
            progress_callback=lambda destination, _progress: progress_targets.add(
                destination
            ),
        )

        self.assertEqual(errors, dict.fromkeys(targets))
        self.assertEqual(progress_targets, set(targets))
        self.assertEqual(
            checksum.hash_value,
            self.service.compute_file_checksum_fresh(self.test_file).hash_value,
        )
        for target in targets:
            self.assertEqual(
                Path(target).read_bytes(), Path(self.test_file).read_bytes()
            )

    def test_fanout_rejects_source_mutation_during_transfer(self):
        source = Path(self.temp_dir) / "changing.bin"
        source.write_bytes(b"A" * 200_000)
        target = str(Path(self.temp_dir) / "changing-copy.bin")
        changed = False

        def mutate_source(_destination, _progress):
            nonlocal changed
            if not changed:
                changed = True
                source.write_bytes(b"B" * 200_000)

        with self.assertRaisesRegex(OSError, "源文件在传输期间发生变化"):
            self.service.copy_file_with_checksum_to_targets(
                str(source), [target], progress_callback=mutate_source
            )

    def test_verify_files_batch_parallel_results_keep_input_order(self):
        pairs = []
        for index in range(5):
            source = Path(self.temp_dir) / f"source-{index}.bin"
            target = Path(self.temp_dir) / f"target-{index}.bin"
            source.write_bytes(f"payload-{index}".encode())
            target.write_bytes(f"payload-{index}".encode())
            pairs.append((str(source), str(target)))
        Path(pairs[3][1]).write_bytes(b"corrupt")

        results = self.service.verify_files_batch(pairs)

        self.assertEqual([item["source"] for item in results], [p[0] for p in pairs])
        self.assertEqual(
            [item["verified"] for item in results], [True, True, True, False, True]
        )

    def test_persistent_cache_survives_service_restart_and_invalidates(self):
        """持久化缓存可跨服务实例复用，文件变化后必须重新计算。"""
        db_path = Path(self.temp_dir) / "checksum-cache.db"
        first_db = DatabaseService(db_path=db_path)
        first_service = ChecksumService(db_service=first_db)
        first = first_service.compute_file_checksum(self.test_file)
        self.assertEqual(first_db.count_checksum_cache(), 1)
        first_db.close_all()

        second_db = DatabaseService(db_path=db_path)
        second_service = ChecksumService(db_service=second_db)
        original_compute = second_service._compute_hash
        compute_calls = []

        def tracked_compute(*args, **kwargs):
            compute_calls.append(True)
            return original_compute(*args, **kwargs)

        second_service._compute_hash = tracked_compute
        restored = second_service.compute_file_checksum(self.test_file)
        self.assertEqual(restored.hash_value, first.hash_value)
        self.assertEqual(compute_calls, [])

        original_size = Path(self.test_file).stat().st_size
        with open(self.test_file, "wb") as file:
            file.write(b"Z" * original_size)
        stat = Path(self.test_file).stat()
        os.utime(self.test_file, ns=(stat.st_atime_ns, first.mtime_ns + 1_000_000_000))

        changed = second_service.compute_file_checksum(self.test_file)
        self.assertNotEqual(changed.hash_value, first.hash_value)
        self.assertEqual(len(compute_calls), 1)
        second_db.close_all()


if __name__ == "__main__":
    unittest.main()
