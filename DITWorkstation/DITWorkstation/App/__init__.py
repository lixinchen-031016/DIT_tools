"""应用配置管理"""

import os
import platform
import sys
from dataclasses import dataclass, field
from pathlib import Path

#: Homebrew 常见可执行文件目录（macOS 打包应用从 Finder 启动时 PATH 不含它们）
_MACOS_HOMEBREW_BIN_DIRS = (
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    "/usr/local/sbin",
)


def ensure_macos_packaged_path() -> list[str]:
    """打包态补齐外部工具搜索路径（幂等）。

    - macOS：Finder / Dock 启动的 .app 不继承登录 shell 的 PATH，需要把
      Homebrew 可执行目录与 PyInstaller ``_MEIPASS`` 补入 PATH。
    - Windows：单文件打包的 ffmpeg/ffprobe 解压到 ``_MEIPASS``，需补入 PATH，
      否则打包冒烟与实际抽帧会误报“未找到 ffmpeg”。
    - 其他平台：冻结态补入 ``_MEIPASS``。
    返回本次新加入的目录列表，便于日志/测试断言。
    """
    if not getattr(sys, "frozen", False):
        return []
    system = platform.system()
    current = [part for part in os.environ.get("PATH", "").split(os.pathsep) if part]
    bundled_dir = getattr(sys, "_MEIPASS", "")
    if system == "Darwin":
        existing = set(current)
        if bundled_dir and bundled_dir not in existing:
            current.insert(0, bundled_dir)
            existing.add(bundled_dir)
        added = [path for path in _MACOS_HOMEBREW_BIN_DIRS if path not in existing]
        if added:
            os.environ["PATH"] = os.pathsep.join([*added, *current])
        return added
    candidates: list[str] = []
    if system == "Windows":
        exe_dir = str(Path(sys.executable).resolve().parent)
        candidates.extend([bundled_dir, exe_dir])
    elif bundled_dir:
        candidates.append(bundled_dir)
    existing = set(current)
    added = []
    for directory in candidates:
        if directory and directory not in existing and directory not in added:
            added.append(directory)
    if added:
        os.environ["PATH"] = os.pathsep.join([*added, *current])
    return added


def _resolve_data_dir() -> Path:
    """
    解析数据目录路径（跨平台 + 冻结态兼容）

    开发模式：代码库根目录下的 data 文件夹
    冻结模式（PyInstaller 打包后）：用户主目录下的应用数据目录
        macOS: ~/Library/Application Support/DITWorkstation
        Windows: %APPDATA%/DITWorkstation
        Linux: ~/.local/share/DITWorkstation
    """
    if getattr(sys, "frozen", False):
        # 打包后：使用各平台标准的用户数据目录（可写）
        app_name = "DITWorkstation"
        system = platform.system()
        if system == "Windows":
            base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
            return Path(base) / app_name
        elif system == "Darwin":
            return Path.home() / "Library" / "Application Support" / app_name
        else:
            return Path.home() / ".local" / "share" / app_name
    # 开发模式：代码库根目录下的 data 文件夹
    return Path(__file__).resolve().parent.parent.parent.parent / "data"


#: FOLDERID_Documents {FDD39AD0-238F-46AF-ADB4-6C85480369C7}
_FOLDERID_DOCUMENTS = "FDD39AD0-238F-46AF-ADB4-6C85480369C7"


def _windows_documents_dir() -> Path | None:
    """读取 Windows「文档」已知文件夹（兼容 OneDrive 重定向与本地化目录）。

    使用 SHGetKnownFolderPath（替代已弃用的 SHGetFolderPathW），
    返回的字符串由 COM 分配，读取后通过 CoTaskMemFree 释放。
    """
    try:
        import ctypes
        import uuid

        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        guid_bytes = uuid.UUID(_FOLDERID_DOCUMENTS).bytes_le
        guid = (ctypes.c_byte * 16).from_buffer_copy(guid_bytes)
        path_ptr = ctypes.c_wchar_p()
        known_folder = shell32.SHGetKnownFolderPath
        try:
            known_folder.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_wchar_p),
            ]
            known_folder.restype = ctypes.c_long
        except (AttributeError, TypeError):
            pass
        hr = known_folder(ctypes.byref(guid), 0, None, ctypes.byref(path_ptr))
        if hr != 0:
            return None
        try:
            value = (path_ptr.value or "").strip()
        finally:
            ole32.CoTaskMemFree(path_ptr)
        if value:
            return Path(value)
    except Exception:
        # 非 Windows 或已知文件夹 API 不可用时回退到默认文档目录
        return None
    return None


def documents_dir() -> Path:
    """返回当前用户的「文档」目录（Windows 走已知文件夹，Linux 支持 XDG）。"""
    system = platform.system()
    if system == "Windows":
        documents = _windows_documents_dir()
        if documents is not None:
            return documents
    elif system == "Linux":
        xdg = (os.environ.get("XDG_DOCUMENTS_DIR") or "").strip()
        if xdg:
            return Path(xdg).expanduser()
    return Path.home() / "Documents"


def _resolve_report_dir() -> Path:
    """解析报告输出目录（跨平台 + 冻结态兼容）。

    Windows 优先使用系统「文档」已知文件夹，避免 OneDrive 重定向或
    本地化目录名导致报告落到非用户预期的位置。
    """
    return documents_dir() / "DIT_Reports"


def _resolve_log_dir() -> Path:
    """解析日志输出目录。

    macOS 使用系统标准用户日志目录（~/Library/Logs/DITWorkstation），
    避免与隐藏配置目录混放，便于 Console.app 查看及排除备份/Spotlight。
    其它平台保持 ~/.dit_workstation/logs。
    """
    if platform.system() == "Darwin":
        return Path.home() / "Library" / "Logs" / "DITWorkstation"
    return Path.home() / ".dit_workstation" / "logs"


@dataclass
class AppConfig:
    """应用全局配置"""

    # 数据库路径（开发态：代码库下 data/；冻结态：用户数据目录）
    db_dir: Path = field(default_factory=_resolve_data_dir)
    db_name: str = "dit_workstation.db"

    # 设置文件目录：固定位置（默认用户数据目录），与数据库目录解耦。
    # 否则更换数据库目录后，settings.json 写入新目录，下次启动时应用在
    # 默认目录里读不到新配置，导致「修改数据库存放点」不生效。
    settings_dir: Path = field(default_factory=_resolve_data_dir)
    _writable_dir_cache: dict[Path, Path] = field(
        default_factory=dict, init=False, repr=False
    )

    @property
    def effective_db_dir(self) -> Path:
        """
        返回实际可写的数据库目录。

        在 macOS 冻结态下，若 adhoc 签名应用被 TCC 拒绝写入
        ~/Library/Application Support/，则回退到 ~/.ditworkstation。
        """
        return self._writable_dir_or_fallback(self.db_dir)

    @property
    def effective_settings_dir(self) -> Path:
        """
        返回实际可写的设置文件目录（与数据库目录解耦）。

        默认使用用户数据目录，不可写时与数据库目录走同一套回退逻辑。
        """
        return self._writable_dir_or_fallback(self.settings_dir)

    def _writable_dir_or_fallback(self, target: Path) -> Path:
        """检查目标目录是否可写，否则依次回退到 ~/.ditworkstation、系统临时目录"""
        import tempfile

        target = Path(target).expanduser()
        cached = self._writable_dir_cache.get(target)
        if cached is not None:
            return cached
        candidates = [target, Path.home() / ".ditworkstation"]
        for cand in candidates:
            try:
                cand.mkdir(parents=True, exist_ok=True)
                # 测试是否真的可写
                with tempfile.NamedTemporaryFile(
                    dir=str(cand), prefix=".dit-write-", delete=True
                ):
                    pass
                self._writable_dir_cache[target] = cand
                return cand
            except (PermissionError, OSError) as exc:
                if isinstance(exc, PermissionError) and platform.system() == "Darwin":
                    sys.stderr.write(
                        "macOS 拒绝写入目录，可能缺少 TCC 文件与文件夹权限："
                        f"{cand}（{exc}）\n"
                    )
                continue
        # 所有标准路径都不可写，回退到系统临时目录
        fallback = Path(tempfile.gettempdir()) / "DITWorkstation"
        fallback.mkdir(parents=True, exist_ok=True)
        self._writable_dir_cache[target] = fallback
        return fallback

    # 校验和配置
    default_checksum_algorithm: str = "xxhash64"  # xxhash64 或 md5
    checksum_buffer_size: int = 1024 * 1024 * 4  # 4MB 缓冲区
    checksum_cache_size: int = 10_000  # 校验和内存缓存最大条数
    checksum_persistent_cache_size: int = 100_000  # 校验和持久化缓存最大条数

    # 历史记录保留策略
    operation_log_retention_days: int = 180  # 操作审计日志保留天数
    task_history_limit_per_project: int = 200  # 每个项目保留的最近任务数

    # 备份配置
    max_parallel_copies: int = 4  # 最大并行拷贝数
    verify_after_copy: bool = True  # 拷贝后验证
    verify_source_reread: bool = (
        False  # 拷贝完成后复读源文件比对（检测劣化存储卡，双倍源读取耗时）
    )

    # 存储卡自动识别
    auto_detect_volume: bool = True  # 检测到存储卡时自动跳转到导入视图并预填源目录
    auto_card_automation_enabled: bool = False  # 检测到存储卡时按规则自动导入/备份
    auto_card_import: bool = True
    auto_card_backup: bool = False
    # 非空时按此顺序执行 SOP；为空时由兼容的导入/备份开关推导步骤。
    auto_card_steps: list[str] = field(default_factory=list)
    auto_card_raw_output_dir: str = ""
    auto_card_report_path: str = ""
    auto_card_template_id: str = ""
    auto_card_project_id: str = ""

    # post-ingest 钩子：相机卡自动流程完成后执行的 shell 命令（空=禁用）。
    # 上下文经环境变量注入（DIT_SOURCE_PATH/DIT_PROJECT_ID/DIT_RESULT 等），
    # 执行逻辑见 Services/hook_service.py。
    post_ingest_hook_command: str = ""

    # 完整性校验调度：间隔小时数（0=禁用）；scope=all/backup
    integrity_check_interval_hours: int = 0
    integrity_check_scope: str = "all"

    # 已处理的存储卡指纹列表（多卡去重）
    # 多卡去重：跳过已处理过的存储卡指纹
    skip_processed_cards: bool = True
    processed_card_fingerprints: list[str] = field(default_factory=list)

    # 存储卡擦除保护状态：指纹 -> verified/pending/failed。
    # verified=备份完成且校验通过（可安全格式化）；pending=仅导入未备份；
    # failed=备份失败或未完成。见 Services/card_identity.py。
    card_verification_states: dict[str, str] = field(default_factory=dict)

    # 保存搜索上限
    saved_search_limit: int = 20

    usage_mode: str = "professional"
    # 检索分页
    search_page_size: int = 500  # 素材库每页显示的条数

    # 支持的RAW格式
    raw_extensions: list[str] = field(
        default_factory=lambda: [
            ".cr2",
            ".cr3",
            ".nef",
            ".arw",
            ".dng",
            ".orf",
            ".rw2",
            ".raf",
            ".pef",
            ".srw",
        ]
    )

    # 支持的图片格式
    image_extensions: list[str] = field(
        default_factory=lambda: [
            ".jpg",
            ".jpeg",
            ".png",
            ".tiff",
            ".tif",
            ".bmp",
            ".gif",
            ".webp",
        ]
    )

    # 支持的视频格式
    video_extensions: list[str] = field(
        default_factory=lambda: [
            ".mp4",
            ".mov",
            ".mkv",
            ".avi",
            ".mxf",
            ".m4v",
            ".wmv",
            ".flv",
            ".webm",
        ]
    )

    # 支持的音频格式
    audio_extensions: list[str] = field(
        default_factory=lambda: [".mp3", ".wav", ".aac", ".flac", ".m4a", ".wma"]
    )

    # 报告输出目录（用户文档下，跨平台可写）
    report_dir: Path = field(default_factory=_resolve_report_dir)

    # 日志输出目录（可经设置界面重设）
    log_dir: Path = field(default_factory=_resolve_log_dir)

    # 缩略图缓存目录；None 时使用 effective_db_dir / "thumbnails"
    thumbnail_cache_dir: Path | None = None

    # 导入配置
    project_work_dir_name: str = "DIT_Workspace"
    import_copy_on_modify: bool = True
    import_default_compute_checksum: bool = True
    import_default_read_metadata: bool = True
    max_import_workers: int = 4  # 导入时并行处理（元数据/校验和读取）的线程数
    # 导入持久化档位：fast（不 fsync）/ standard（按批/周期刷盘）/ strict（逐文件 fsync）
    import_persistence_mode: str = "standard"
    # 元数据读取模式：fast（仅文件信息）/ standard（同步含超时）/ full（同步+超时队列回填）
    import_metadata_mode: str = "standard"
    metadata_read_timeout_seconds: float = 5.0
    # 导入列表分页（大目录扫描后只渲染当前页）
    import_page_size: int = 5000
    # 扫描/复制流式批处理大小
    scan_batch_size: int = 500
    # 缩略图视频抽帧并发上限
    thumbnail_video_workers: int = 2
    # 备份 manifest / 数据库校验缓存批量写入大小
    checksum_cache_flush_batch: int = 500
    # 文件管理器精确选中大目录保护阈值
    file_manager_large_dir_threshold: int = 50_000

    @property
    def db_path(self) -> Path:
        return self.effective_db_dir / self.db_name

    @property
    def effective_thumbnail_dir(self) -> Path:
        """实际缩略图缓存目录（未单独设置时跟随数据库目录）。"""
        if self.thumbnail_cache_dir:
            return self.thumbnail_cache_dir
        if platform.system() == "Darwin" and getattr(sys, "frozen", False):
            return Path.home() / "Library" / "Caches" / "DITWorkstation" / "thumbnails"
        return self.effective_db_dir / "thumbnails"

    @property
    def all_media_extensions(self) -> list[str]:
        """所有支持的媒体格式（图片+视频+RAW+音频）"""
        return (
            self.image_extensions
            + self.video_extensions
            + self.raw_extensions
            + self.audio_extensions
        )

    def is_media_file(self, filename: str) -> bool:
        """判断是否为媒体文件"""
        ext = Path(filename).suffix.lower()
        return ext in self.all_media_extensions

    def is_image_file(self, filename: str) -> bool:
        """判断是否为图片文件"""
        ext = Path(filename).suffix.lower()
        return ext in self.image_extensions

    def is_video_file(self, filename: str) -> bool:
        """判断是否为视频文件"""
        ext = Path(filename).suffix.lower()
        return ext in self.video_extensions

    def is_raw_file(self, filename: str) -> bool:
        """判断是否为RAW文件"""
        ext = Path(filename).suffix.lower()
        return ext in self.raw_extensions

    def is_audio_file(self, filename: str) -> bool:
        """判断是否为音频文件"""
        ext = Path(filename).suffix.lower()
        return ext in self.audio_extensions

    def ensure_dirs(self):
        """确保必要目录存在（含多级回退）"""
        # db_dir 经 effective_db_dir 自动处理多级回退
        _ = self.effective_db_dir
        # report_dir 同样尝试创建，失败时复用同一回退逻辑
        try:
            self.report_dir.mkdir(parents=True, exist_ok=True)
        except (PermissionError, OSError):
            self.report_dir = self._writable_dir_or_fallback(
                Path.home() / ".ditworkstation" / "reports"
            )
        # 日志目录
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
        except (PermissionError, OSError):
            self.log_dir = self._writable_dir_or_fallback(
                Path.home() / ".ditworkstation" / "logs"
            )
        # 应用自有日志/缩略图缓存目录：macOS 下排除 Spotlight 与 Time Machine
        try:
            thumb_dir = self.effective_thumbnail_dir
            thumb_dir.mkdir(parents=True, exist_ok=True)
        except (PermissionError, OSError):
            thumb_dir = None
        if platform.system() == "Darwin":
            from DITWorkstation.Utils.common import apply_macos_storage_exclusions

            apply_macos_storage_exclusions(self.log_dir)
            if thumb_dir is not None:
                apply_macos_storage_exclusions(thumb_dir)


# 全局配置实例
config = AppConfig()
