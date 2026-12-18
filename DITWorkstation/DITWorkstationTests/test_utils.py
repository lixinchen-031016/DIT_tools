"""Utils 层纯函数单元测试 - Phase 1.5"""

import os
import shutil
import sys
import tempfile
import unicodedata
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from DITWorkstation.App import config
from DITWorkstation.Utils.common import (
    add_recent_path,
    calculate_speed,
    clear_recent_paths,
    count_recent_paths,
    find_overwrite_conflicts,
    format_size,
    generate_log_message,
    generate_timestamp,
    get_file_extension,
    get_file_stem,
    get_metadata_service,
    get_report_service,
    is_network_or_synced_path,
    normalize_name_key,
    normalize_path,
    now_local,
    now_local_iso,
    resolve_project_directory,
    sanitize_filename,
)
from DITWorkstation.Utils.scanner import iter_scan_files, scan_files


class TestFormatSize(unittest.TestCase):
    """format_size 边界测试"""

    def test_bytes(self):
        self.assertEqual(format_size(0), "0 B")
        self.assertEqual(format_size(512), "512 B")
        self.assertEqual(format_size(1023), "1023 B")

    def test_kb(self):
        self.assertEqual(format_size(1024), "1.0 KB")
        self.assertEqual(format_size(2048), "2.0 KB")

    def test_mb(self):
        self.assertEqual(format_size(1024 * 1024), "1.0 MB")
        self.assertEqual(format_size(10 * 1024 * 1024), "10.0 MB")

    def test_gb(self):
        self.assertEqual(format_size(1024**3), "1.00 GB")
        self.assertEqual(format_size(int(2.5 * 1024**3)), "2.50 GB")


class TestScanner(unittest.TestCase):
    def test_iter_scan_files_matches_compatibility_wrapper(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, "a.mov").write_bytes(b"a")
            Path(root, "b.jpg").write_bytes(b"b")
            expected = scan_files(root, extensions={".mov"})
            assert list(iter_scan_files(root, extensions={".mov"})) == expected

    def test_cancel_check_interrupts_directory_walk(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, "nested").mkdir()
            Path(root, "nested", "clip.cr2").write_bytes(b"raw")
            with self.assertRaises(InterruptedError):
                scan_files(root, cancel_check=lambda: True)

    def test_hidden_directories_are_skipped(self):
        """隐藏目录（Unix 点前缀 / Windows 隐藏属性）不应被扫描。"""
        with tempfile.TemporaryDirectory() as root:
            Path(root, "visible").mkdir()
            Path(root, "visible", "a.cr2").write_bytes(b"raw")
            Path(root, ".hidden").mkdir()
            Path(root, ".hidden", "b.cr2").write_bytes(b"raw")

            names = {p.name for p in scan_files(root)}
            self.assertEqual(names, {"a.cr2"})
            self.assertEqual(
                {p.name for p in scan_files(root, include_hidden=True)},
                {"a.cr2", "b.cr2"},
            )


class TestSanitizeFilename(unittest.TestCase):
    """sanitize_filename 非法字符清理"""

    def test_clean(self):
        self.assertEqual(sanitize_filename("normal_file.txt"), "normal_file.txt")

    def test_illegal_chars(self):
        # 所有 Windows 非法字符都应被替换为 _
        result = sanitize_filename('a\\b/c:d*e?"f<g>h|i')
        self.assertNotIn("\\", result)
        self.assertNotIn("/", result)
        self.assertNotIn(":", result)
        self.assertNotIn("*", result)
        self.assertNotIn("?", result)
        self.assertNotIn('"', result)
        self.assertNotIn("<", result)
        self.assertNotIn(">", result)
        self.assertNotIn("|", result)

    def test_multiple_illegal(self):
        self.assertEqual(sanitize_filename("a:b:c"), "a_b_c")

    def test_windows_reserved_device_names(self):
        """Windows 保留设备名（CON/PRN/AUX/NUL/COM1-9/LPT1-9）应被规避"""
        for name in (
            "CON",
            "con",
            "CON.cr2",
            "NUL.txt",
            "COM1.jpg",
            "COM9.CR2",
            "LPT1.tar",
            "LPT9.dng",
            "PRN",
            "AUX.mov",
        ):
            result = sanitize_filename(name)
            self.assertTrue(result.startswith("_"), f"{name} -> {result}")

    def test_not_reserved_similar_names(self):
        """普通文件名不受保留名规则影响"""
        self.assertEqual(sanitize_filename("console.cr2"), "console.cr2")
        self.assertEqual(sanitize_filename("company.mp4"), "company.mp4")
        self.assertEqual(sanitize_filename("com1x.cr2"), "com1x.cr2")

    def test_trailing_dot_and_space_stripped(self):
        """Windows 不允许文件名结尾为点或空格"""
        self.assertEqual(sanitize_filename("IMG_001."), "IMG_001")
        self.assertEqual(sanitize_filename("IMG_001. "), "IMG_001")
        self.assertEqual(sanitize_filename("folder "), "folder")

    def test_nfc_normalization(self):
        """macOS NFD 形式的文件名应归一化为 NFC"""
        nfc = "café.cr2"
        nfd = unicodedata.normalize("NFD", nfc)
        self.assertNotEqual(nfc, nfd)
        self.assertEqual(sanitize_filename(nfd), nfc)

    def test_control_chars_replaced(self):
        """Windows 禁止的控制字符也应被替换。"""
        result = sanitize_filename("a\x00b\x1fc\x7f")
        self.assertNotIn("\x00", result)
        self.assertNotIn("\x1f", result)

    def test_long_name_truncated_to_safe_bytes(self):
        """超长文件名按 UTF-8 字节截断且保留扩展名。"""
        result = sanitize_filename("长" * 300 + ".cr2")
        self.assertLessEqual(len(result.encode("utf-8")), 180)
        self.assertTrue(result.endswith(".cr2"))
        self.assertTrue(result.startswith("长"))


class TestResolveProjectDirectory(unittest.TestCase):
    def test_uses_sanitized_name(self):
        with tempfile.TemporaryDirectory() as root:
            target = resolve_project_directory(root, "A:B/C")
        self.assertEqual(target, Path(root) / "A_B_C")

    @unittest.skipIf(os.name == "nt", "Windows 不允许创建含冒号的目录")
    def test_reuses_existing_legacy_directory(self):
        """macOS/Linux 上已存在含冒号的历史目录时继续复用，避免素材分裂。"""
        with tempfile.TemporaryDirectory() as root:
            legacy = Path(root) / "A:B"
            legacy.mkdir()
            self.assertEqual(resolve_project_directory(root, "A:B"), legacy)


class TestNetworkOrSyncedPath(unittest.TestCase):
    def test_normal_local_dir_is_safe(self):
        with tempfile.TemporaryDirectory() as root:
            risky, reason = is_network_or_synced_path(root)
        self.assertFalse(risky, reason)

    def test_common_sync_dir_is_detected(self):
        risky, reason = is_network_or_synced_path(Path.home() / "Dropbox" / "proj")
        self.assertTrue(risky)
        self.assertIn("Dropbox", reason)


class TestNormalizeNameKey(unittest.TestCase):
    """normalize_name_key 跨系统文件名比较键"""

    def test_unicode_forms_equal(self):
        """NFD 与 NFC 两种表示应得到相同比较键"""
        nfc = "café.cr2"
        nfd = unicodedata.normalize("NFD", nfc)
        self.assertEqual(normalize_name_key(nfc), normalize_name_key(nfd))

    def test_case_insensitive(self):
        """比较键不区分大小写"""
        self.assertEqual(
            normalize_name_key("IMG_001.CR2"), normalize_name_key("img_001.cr2")
        )


class TestFileExtension(unittest.TestCase):
    """get_file_extension / get_file_stem"""

    def test_extension_with_dot(self):
        self.assertEqual(get_file_extension("/path/IMG.CR2"), ".cr2")
        self.assertEqual(get_file_extension("file.tar.gz"), ".gz")

    def test_extension_without_dot(self):
        self.assertEqual(get_file_extension("/path/IMG.CR2", include_dot=False), "cr2")

    def test_no_extension(self):
        self.assertEqual(get_file_extension("/path/README"), "")

    def test_stem(self):
        self.assertEqual(get_file_stem("/path/IMG_001.cr2"), "IMG_001")
        self.assertEqual(get_file_stem("archive.tar.gz"), "archive.tar")


class TestCalculateSpeed(unittest.TestCase):
    """calculate_speed 边界"""

    def test_zero_time(self):
        self.assertEqual(calculate_speed(0, 1024), 0.0)

    def test_negative_time(self):
        self.assertEqual(calculate_speed(-1, 1024), 0.0)

    def test_normal(self):
        # 1MB in 1s = 1 MB/s
        speed = calculate_speed(1.0, 1024 * 1024)
        self.assertAlmostEqual(speed, 1.0, places=2)


class TestTimestampHelpers(unittest.TestCase):
    """generate_timestamp / generate_log_message 格式"""

    def test_timestamp_format(self):
        ts = generate_timestamp()
        # YYYYMMDD_HHMMSS
        self.assertEqual(len(ts), 15)
        self.assertEqual(ts[8], "_")

    def test_log_message_format(self):
        msg = generate_log_message("hello")
        # [HH:MM:SS] hello
        self.assertTrue(msg.startswith("["))
        self.assertIn("] hello", msg)
        # 时间戳部分 [HH:MM:SS] 共 10 字符
        self.assertEqual(len(msg.split("] ")[0] + "]"), 10)

    def test_local_timestamps_include_offset(self):
        """新生成的持久化时间戳带时区，旧无时区字符串仍可读取。"""
        current = now_local()
        serialized = now_local_iso()
        self.assertIsNotNone(current.utcoffset())
        self.assertIsNotNone(datetime.fromisoformat(serialized).utcoffset())
        self.assertIsNone(datetime.fromisoformat("2026-01-01T00:00:00").utcoffset())


class TestNormalizePath(unittest.TestCase):
    """normalize_path 路径规范化测试

    回归：DB 入库时 file_path 必须与查询时的表示形式一致，
    否则在符号链接 / 相对路径场景下会匹配失败。
    """

    def test_empty_string(self):
        """空字符串原样返回"""
        self.assertEqual(normalize_path(""), "")

    def test_relative_path_resolved_to_absolute(self):
        """相对路径解析为绝对路径"""
        with tempfile.TemporaryDirectory() as tmp:
            # 在 tmp 下创建一个文件，用相对路径引用
            fp = Path(tmp) / "img.cr2"
            fp.write_bytes(b"x")
            # 切到 tmp 目录，用相对路径引用
            old_cwd = os.getcwd()
            try:
                os.chdir(tmp)
                result = normalize_path("img.cr2")
                # 应解析为 tmp 下的绝对路径
                self.assertEqual(Path(result), fp.resolve())
                self.assertTrue(Path(result).is_absolute())
            finally:
                os.chdir(old_cwd)

    def test_dotdot_collapsed(self):
        """含 .. 的路径被折叠"""
        with tempfile.TemporaryDirectory() as tmp:
            sub = Path(tmp) / "sub"
            sub.mkdir()
            fp = sub / "img.cr2"
            fp.write_bytes(b"x")
            # tmp/sub/../sub/img.cr2 应折叠为 tmp/sub/img.cr2
            messy = str(Path(tmp) / "sub" / ".." / "sub" / "img.cr2")
            result = normalize_path(messy)
            self.assertEqual(Path(result), fp.resolve())

    def test_symlink_resolved(self):
        """符号链接被解析到真实路径（macOS /var -> /private/var 场景）"""
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir()
            fp = real / "img.cr2"
            fp.write_bytes(b"x")
            link = Path(tmp) / "link"
            try:
                link.symlink_to(real, target_is_directory=True)
            except OSError:
                self.skipTest("当前环境不支持创建符号链接")
            # 通过符号链接引用文件，应解析到真实路径
            via_link = str(link / "img.cr2")
            result = normalize_path(via_link)
            self.assertEqual(Path(result), fp.resolve())
            # 结果不应包含 link 路径
            self.assertNotIn("link", result)

    def test_nonexistent_path_returns_resolved_form(self):
        """不存在的路径仍返回 resolve 后的形式（不抛异常）"""
        result = normalize_path("/definitely/not/exist/img.cr2")
        # 应是绝对路径
        self.assertTrue(Path(result).is_absolute())
        # 不抛异常
        self.assertIsInstance(result, str)

    def test_idempotent(self):
        """对已规范化的路径再次规范化应无变化"""
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "img.cr2"
            fp.write_bytes(b"x")
            once = normalize_path(str(fp))
            twice = normalize_path(once)
            self.assertEqual(once, twice)

    def test_unicode_forms_produce_same_key(self):
        """NFD/NFC 两种表示应归一化为同一 DB 路径键（跨系统兼容）"""
        with tempfile.TemporaryDirectory() as tmp:
            # 以 NFC 形式创建真实文件；macOS APFS 读取路径时会返回 NFD
            fp = Path(tmp) / "café.cr2"
            fp.write_bytes(b"x")
            nfc_path = normalize_path(str(fp))
            nfd_path = normalize_path(
                str(Path(tmp) / unicodedata.normalize("NFD", "café.cr2"))
            )
            self.assertEqual(nfc_path, nfd_path)
            self.assertEqual(unicodedata.normalize("NFC", nfc_path), nfc_path)


class TestFindOverwriteConflicts(unittest.TestCase):
    """find_overwrite_conflicts 跨平台冲突检测"""

    def test_case_insensitive_conflict(self):
        """大小写不同但同名（Windows/APFS 不区分大小写）应判定为冲突"""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            target.mkdir()
            # 目标盘已有小写扩展名文件，源文件为大写扩展名
            (target / "IMG_001.cr2").write_bytes(b"x")
            conflicts = find_overwrite_conflicts(["/src/IMG_001.CR2"], [str(target)])
            self.assertEqual(conflicts[str(target)], ["IMG_001.CR2"])

    def test_no_conflict(self):
        """文件名完全不同的文件不应判定为冲突"""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            target.mkdir()
            (target / "other.CR2").write_bytes(b"x")
            conflicts = find_overwrite_conflicts(["/src/IMG_001.CR2"], [str(target)])
            self.assertEqual(conflicts, {})

    def test_unicode_forms_conflict(self):
        """NFD/NFC 不同表示的同名文件应判定为冲突（跨系统）"""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            target.mkdir()
            (target / "café.cr2").write_bytes(b"x")
            nfd_name = unicodedata.normalize("NFD", "café.CR2")
            conflicts = find_overwrite_conflicts([f"/src/{nfd_name}"], [str(target)])
            self.assertEqual(conflicts[str(target)], [nfd_name])


class TestRecentPaths(unittest.TestCase):
    """最近路径记录的写入/计数/清空"""

    def setUp(self):
        self.category = "test_recent_util"
        self.temp_dir = tempfile.mkdtemp()
        self._orig_db_dir = config.db_dir
        config.db_dir = Path(self.temp_dir) / "appdata"
        clear_recent_paths(self.category)

    def tearDown(self):
        clear_recent_paths(self.category)
        clear_recent_paths("other_category_test")
        config.db_dir = self._orig_db_dir
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_add_and_count(self):
        """写入路径后计数增加，且全部类别计数包含它"""
        before = count_recent_paths()
        add_recent_path("/tmp/foo", self.category)
        add_recent_path("/tmp/bar", self.category)
        self.assertEqual(count_recent_paths(), before + 2)

    def test_clear_all(self):
        """clear_recent_paths('all') 清空全部类别"""
        add_recent_path("/tmp/foo", self.category)
        add_recent_path("/tmp/baz", "other_category_test")
        cleared = clear_recent_paths("all")
        self.assertGreaterEqual(cleared, 2)
        self.assertEqual(count_recent_paths(), 0)


class TestMediainfoLibPaths(unittest.TestCase):
    """MetadataService._get_mediainfo_lib_paths 打包态动态库查找路径"""

    @staticmethod
    def _with_meipass(path):
        import sys as _sys

        from DITWorkstation.Services.metadata_service import MetadataService

        orig = getattr(_sys, "_MEIPASS", None)
        _sys._MEIPASS = path
        try:
            return MetadataService._get_mediainfo_lib_paths()
        finally:
            if orig is None:
                del _sys._MEIPASS
            else:
                _sys._MEIPASS = orig

    def test_bundled_lib_path_prepended(self):
        """打包态应优先包含 _MEIPASS 下的随包动态库"""
        paths = self._with_meipass("/fake/bundle")
        if sys.platform == "win32":
            # 实现内使用 Path 拼接，Windows 下会规范化为反斜杠分隔符
            self.assertEqual(paths[0], str(Path("/fake/bundle") / "MediaInfo.dll"))
        elif sys.platform == "darwin":
            self.assertEqual(
                paths[0], str(Path("/fake/bundle") / "libmediainfo.0.dylib")
            )
        else:
            self.assertEqual(paths[0], str(Path("/fake/bundle") / "libmediainfo.so.0"))

    def test_dev_mode_has_no_bundle_path(self):
        """开发态（无 _MEIPASS）不应包含打包目录"""
        import sys as _sys

        from DITWorkstation.Services.metadata_service import MetadataService

        orig = getattr(_sys, "_MEIPASS", None)
        if orig is not None:
            del _sys._MEIPASS
        try:
            paths = MetadataService._get_mediainfo_lib_paths()
        finally:
            if orig is not None:
                _sys._MEIPASS = orig
            self.assertFalse(any("_MEIPASS" in p for p in paths))


class TestSharedServices(unittest.TestCase):
    """共享服务入口应在同一进程内复用实例。"""

    def test_stateless_services_are_shared(self):
        self.assertIs(get_metadata_service(), get_metadata_service())
        self.assertIs(get_report_service(), get_report_service())


if __name__ == "__main__":
    unittest.main()
