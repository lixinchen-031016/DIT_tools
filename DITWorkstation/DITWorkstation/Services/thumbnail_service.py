"""素材缩略图生成与缓存服务。

设计要点：
- 缓存目录：config.effective_db_dir / "thumbnails"，命名 {cache_key}_{size}.png
- 命中缓存同步返回 QPixmap；未命中投递到 QThreadPool 异步生成，完成后发 thumbnail_ready
- 图片：Pillow Image.thumbnail 解码缩放
- RAW：回退链 rawpy 内嵌预览提取（extract_thumb，毫秒级、全尺寸清晰）
  → Pillow 直接解码（rawpy 缺失时兜底，部分 RAW 只能取到低清小图）
  → EXIF 内嵌 JPEG/TIFF 预览（exifread）→ rawpy 全量解码（最慢，最后手段）
- 视频：回退链 ffmpeg 抽第 1 秒帧 → macOS 系统 QuickLook（qlmanage，无需安装）
  → PyAV；全部解码失败时返回 None 显示占位图
- QThreadPool 限 4 并发，避免大批量时抢占主线程
"""

import io
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot
from PySide6.QtGui import QPixmap

from DITWorkstation.App import config
from DITWorkstation.Utils import logger

# 缩略图尺寸档位
SIZE_SMALL = 64  # 表格列用
SIZE_LARGE = 320  # 详情面板用


class ThumbnailService(QObject):
    """缩略图生成与缓存服务（线程安全单例）。"""

    # 缩略图生成完成信号：(cache_key, pixmap)
    thumbnail_ready = Signal(str, QPixmap)
    _thumbnail_bytes_ready = Signal(str, bytes)

    def __init__(self):
        super().__init__()
        self._thumbnail_bytes_ready.connect(self._emit_thumbnail_pixmap)
        self._cache_dir = config.effective_thumbnail_dir
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        # 复用全局 QThreadPool，限制并发避免大批量导入时抢占资源
        self._pool = QThreadPool.globalInstance()
        self._pool.setMaxThreadCount(4)
        self._inflight: set[tuple[str, int]] = set()
        self._workers: dict[tuple[str, int], _ThumbnailWorker] = {}
        self._inflight_lock = threading.Lock()
        self._generation = 0
        self._worker_generations: dict[tuple[str, int], int] = {}
        # 视频抽帧依赖 ffmpeg：优先 PATH，冻结态再查 _MEIPASS/可执行目录
        self._ffmpeg_path = ThumbnailService.resolve_tool_path("ffmpeg")
        self._ffprobe_path = ThumbnailService.resolve_tool_path("ffprobe")
        self._ffmpeg_available = self._ffmpeg_path is not None
        # 限制并发视频抽帧，避免多路 ffmpeg 抢占 CPU/IO
        self._video_semaphore = threading.BoundedSemaphore(
            max(1, int(getattr(config, "thumbnail_video_workers", 2)))
        )
        if not self._ffmpeg_available:
            logger.info(
                "未检测到 ffmpeg，视频缩略图将尝试 macOS QuickLook / PyAV 备选方案"
            )

    def start_generation(self) -> int:
        """开始新的预览代次：丢弃并取消旧代次的缩略图任务。"""
        with self._inflight_lock:
            self._generation += 1
            generation = self._generation
            workers = list(self._workers.values())
            self._workers.clear()
            self._inflight.clear()
            self._worker_generations.clear()
        for worker in workers:
            worker.cancel()
        return generation

    def cancel_all(self) -> None:
        """取消全部排队/运行中的缩略图任务（不等待阻塞中的解码结束）。"""
        with self._inflight_lock:
            workers = list(self._workers.values())
            self._workers.clear()
            self._inflight.clear()
            self._worker_generations.clear()
        for worker in workers:
            worker.cancel()

    @staticmethod
    def resolve_tool_path(name: str) -> str | None:
        """跨平台解析 ffmpeg/ffprobe：PATH 优先，冻结态查 _MEIPASS 与程序目录。"""
        found = shutil.which(name)
        if found:
            return found
        search_dirs: list[Path] = []
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            search_dirs.append(Path(meipass))
            search_dirs.append(Path(meipass) / "bin")
        if sys.executable:
            exe_dir = Path(sys.executable).resolve().parent
            search_dirs.append(exe_dir)
            if platform.system() == "Darwin" and exe_dir.name == "MacOS":
                search_dirs.append(exe_dir.parent / "Frameworks")
        filenames = (f"{name}.exe", name) if os.name == "nt" else (name,)
        for directory in search_dirs:
            for filename in filenames:
                candidate = directory / filename
                if candidate.is_file() and (
                    os.name == "nt" or os.access(candidate, os.X_OK)
                ):
                    return str(candidate)
        return None

    @staticmethod
    def _probe_tool_version(tool_path: str | None) -> str:
        if not tool_path:
            return ""
        try:
            result = subprocess.run(
                [tool_path, "-version"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            first_line = (result.stdout or result.stderr or "").splitlines()
            return first_line[0].strip() if first_line else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    def diagnose_tools(self) -> dict:
        """返回 ffmpeg/ffprobe 依赖、版本与架构诊断信息（日志/打包冒烟使用）。"""
        machine = platform.machine()
        info = {
            "platform": platform.system().lower(),
            "arch": machine,
            "ffmpeg": {
                "available": self._ffmpeg_available,
                "path": self._ffmpeg_path or "",
                "version": self._probe_tool_version(self._ffmpeg_path),
            },
            "ffprobe": {
                "available": self._ffprobe_path is not None,
                "path": self._ffprobe_path or "",
                "version": self._probe_tool_version(self._ffprobe_path),
            },
        }
        logger.info(f"视频工具诊断: {info}")
        return info

    @Slot(str, bytes)
    def _emit_thumbnail_pixmap(self, cache_key: str, data: bytes) -> None:
        pixmap = QPixmap()
        pixmap.loadFromData(data)
        if not pixmap.isNull():
            self.thumbnail_ready.emit(cache_key, pixmap)

    def get_thumbnail(
        self,
        cache_key: str,
        file_path: str,
        asset_type: str,
        size: int = SIZE_SMALL,
        generation: int | None = None,
    ) -> QPixmap | None:
        """同步取缓存；未命中返回 None 并异步生成。

        Args:
            cache_key: 缓存键。已入库素材用 asset_id；未入库文件用路径哈希
            file_path: 素材绝对路径
            asset_type: 素材类型（image/video/raw/audio）
            size: 目标尺寸（边长 px）
            generation: 可选代次；小于当前代次的请求直接丢弃（快速切换选中行）
        """
        cache_file = self._cache_dir / f"{cache_key}_{size}.png"
        if cache_file.exists():
            pix = QPixmap(str(cache_file))
            if not pix.isNull():
                return pix
        # 未命中：同一素材/尺寸只允许一个后台生成任务。
        request_key = (cache_key, size)
        with self._inflight_lock:
            if generation is not None and generation < self._generation:
                return None
            if request_key in self._inflight:
                return None
            while len(self._workers) >= 16:
                oldest_key = next(iter(self._workers))
                self._workers.pop(oldest_key, None)
                self._inflight.discard(oldest_key)
                self._worker_generations.pop(oldest_key, None)
            self._inflight.add(request_key)
            self._worker_generations[request_key] = (
                self._generation if generation is None else generation
            )
        worker = _ThumbnailWorker(
            self, cache_key, file_path, asset_type, size, cache_file
        )
        with self._inflight_lock:
            self._workers[request_key] = worker
        try:
            self._pool.start(worker)
        except Exception:
            with self._inflight_lock:
                self._inflight.discard(request_key)
                self._workers.pop(request_key, None)
                self._worker_generations.pop(request_key, None)
            raise
        return None

    @property
    def cache_dir(self) -> Path:
        """缩略图缓存目录。"""
        return self._cache_dir

    def set_cache_dir(self, path: Path):
        """重设缩略图缓存目录（运行期生效，旧缓存保留待清理）。"""
        path = Path(path)
        path.mkdir(parents=True, exist_ok=True)
        self._cache_dir = path
        logger.info(f"缩略图缓存目录已更新: {path}")

    def close(self):
        """等待缩略图任务结束，供单例重置/应用退出使用。"""
        self._pool.waitForDone()
        with self._inflight_lock:
            self._inflight.clear()

    def cache_size(self) -> int:
        """返回缩略图缓存占用总字节数。"""
        total = 0
        try:
            for p in self._cache_dir.glob("*.png"):
                total += p.stat().st_size
        except OSError:
            pass
        return total

    def clear_cache(self) -> int:
        """清空缩略图缓存，返回删除的文件数。"""
        removed = 0
        try:
            for p in self._cache_dir.glob("*.png"):
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        except OSError:
            pass
        if removed:
            logger.info(f"缩略图缓存已清理: {removed} 个文件")
        return removed

    def _generate(
        self,
        file_path: str,
        asset_type: str,
        size: int,
        cancel_check=None,
    ) -> bytes | None:
        """实际生成 PNG bytes。失败返回 None（调用方显示占位图）。"""
        if cancel_check is not None and cancel_check():
            return None
        p = Path(file_path)
        if not p.exists():
            return None
        ext = p.suffix.lower()
        try:
            if ext in config.image_extensions or ext in config.raw_extensions:
                return self._gen_image(file_path, size)
            elif ext in config.video_extensions:
                return self._gen_video(file_path, size, cancel_check=cancel_check)
        except InterruptedError:
            return None
        except Exception as e:
            logger.debug(f"缩略图生成失败 {file_path}: {e}")
        return None

    def _gen_image(self, file_path: str, size: int) -> bytes | None:
        """生成图片/RAW 缩略图（PNG bytes）。

        回退链：
        0. RAW 优先走 rawpy extract_thumb 内嵌预览（毫秒级、全尺寸清晰，
           实测 Nikon NEF 65MB 仅约 45ms；Pillow 直解只能取到 160x120 低清小图，
           全量 postprocess 则需数百毫秒）；
        1. Pillow 直接解码（jpg/png/tiff/webp 等，rawpy 缺失/失败时的 RAW 兜底）；
        2. EXIF 内嵌 JPEG/TIFF 预览（exifread，覆盖部分相机的 MakerNote 预览）；
        3. rawpy 全量解码（正式发布依赖，最慢的最后手段）。
        """
        from PIL import Image

        is_raw = Path(file_path).suffix.lower() in config.raw_extensions

        # 0. RAW：libraw 内嵌大图预览（最快且清晰）
        if is_raw:
            data = self._decode_raw_thumb(file_path, size)
            if data:
                return data

        # 1. 直接解码
        try:
            with Image.open(file_path) as img:
                return self._to_png(img, size)
        except Exception as e:
            logger.debug(f"Pillow 直接解码失败，尝试内嵌预览 {file_path}: {e}")

        # 2. EXIF 内嵌预览（Sony ARW / Canon CR2 / Nikon NEF 等普遍内嵌）
        preview = self._extract_embedded_preview(file_path)
        if preview:
            try:
                with Image.open(io.BytesIO(preview)) as img:
                    return self._to_png(img, size)
            except Exception as e:
                logger.debug(f"EXIF 内嵌预览解码失败 {file_path}: {e}")

        # 3. rawpy 全量解码（仅 RAW）
        if is_raw:
            return self._decode_rawpy(file_path, size)
        return None

    @staticmethod
    def _to_png(img, size: int) -> bytes:
        """把 PIL Image 缩放并编码为 PNG bytes（模式统一，保证 Qt 可加载）。"""
        img.thumbnail((size, size))
        buf = io.BytesIO()
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        img.save(buf, format="PNG")
        return buf.getvalue()

    @staticmethod
    def _extract_embedded_preview(file_path: str) -> bytes | None:
        """从 EXIF 提取相机内嵌的 JPEG/TIFF 预览字节（无额外依赖）。

        exifread.process_file 在 extract_thumbnail 开启（默认）时会解析
        JPEGInterchangeFormat / MakerNote 中的预览，写入 tags 的
        "JPEGThumbnail"（JPEG）或 "TIFFThumbnail"（未压缩 TIFF）键。
        """
        try:
            import exifread

            with open(file_path, "rb") as fh:
                tags = exifread.process_file(fh, details=False)
            for key in ("JPEGThumbnail", "TIFFThumbnail"):
                val = tags.get(key)
                if val is None:
                    continue
                if hasattr(val, "values"):
                    val = val.values
                if isinstance(val, (bytes, bytearray)) and val:
                    return bytes(val)
        except Exception as e:
            logger.debug(f"EXIF 内嵌预览读取失败 {file_path}: {e}")
        return None

    @staticmethod
    def _decode_raw_thumb(file_path: str, size: int) -> bytes | None:
        """用 rawpy 提取 RAW 内嵌预览图（毫秒级，清晰度远高于 Pillow 低清小图）。

        rawpy.extract_thumb 直接读取相机写入的预览 JPEG/RGB，
        不做 RAW 显影；JPEG 流用 draft() 按 DCT 缩放快速解码。
        失败返回 None，由调用方走后续回退链。
        """
        try:
            import rawpy
            from PIL import Image
        except ImportError:
            return None
        try:
            with rawpy.imread(str(file_path)) as raw:
                thumb = raw.extract_thumb()
            # 用数据类型区分两种预览格式（rawpy 无类型存根，直接引用
            # ThumbFormat 枚举会触发 pyright reportPrivateImportUsage）：
            # JPEG 预览返回 bytes，RGB 像素预览返回 ndarray
            data = thumb.data
            if isinstance(data, bytes):
                img = Image.open(io.BytesIO(data))
                img.draft("RGB", (size, size))
            else:
                img = Image.fromarray(data)
            return ThumbnailService._to_png(img, size)
        except Exception as e:
            logger.debug(f"RAW 内嵌预览提取失败 {file_path}: {e}")
            return None

    @staticmethod
    def _decode_rawpy(file_path: str, size: int) -> bytes | None:
        """用 rawpy（libraw）全量解码 RAW 为缩略图。

        rawpy 是正式发布依赖；ImportError 防御仅用于开发环境或损坏安装。
        """
        try:
            import rawpy
            from PIL import Image
        except ImportError:
            return None
        try:
            with rawpy.imread(str(file_path)) as raw:
                rgb = raw.postprocess(half_size=True, use_camera_wb=True)
            return ThumbnailService._to_png(Image.fromarray(rgb), size)
        except Exception as e:
            logger.debug(f"rawpy 解码失败 {file_path}: {e}")
            return None

    def _gen_video(self, file_path: str, size: int, cancel_check=None) -> bytes | None:
        """生成视频缩略图（PNG bytes），带并发上限与可取消 subprocess。

        回退链（全部失败返回 None，UI 显示占位图）：
        1. ffmpeg 抽第 1 秒帧（PATH 中可用时）；
        2. macOS 系统 QuickLook（qlmanage，无第三方依赖）；
        3. PyAV（正式依赖 av，seek 到第 1 秒后解码）。
        """
        self._video_semaphore.acquire()
        try:
            if cancel_check is not None and cancel_check():
                return None
            frame = self._ffmpeg_frame(file_path, size, cancel_check=cancel_check)
            if frame:
                return frame
            if cancel_check is not None and cancel_check():
                return None
            frame = self._qlmanage_frame(file_path, size, cancel_check=cancel_check)
            if frame:
                return frame
            frame = self._av_frame(file_path, size, cancel_check=cancel_check)
            if frame:
                return frame
            return None
        finally:
            self._video_semaphore.release()

    def _ffmpeg_frame(
        self, file_path: str, size: int, cancel_check=None
    ) -> bytes | None:
        """用 ffmpeg 抽视频第 1 秒帧并缩放（PNG bytes）。"""
        if not self._ffmpeg_available:
            return None
        cmd = [
            self._ffmpeg_path or "ffmpeg",
            "-y",
            "-ss",
            "1",
            "-i",
            file_path,
            "-frames:v",
            "1",
            "-vf",
            f"scale={size}:-1",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "pipe:1",
        ]
        try:
            result = ThumbnailService._run_tool(
                cmd, timeout=15, cancel_check=cancel_check
            )
            if result is not None and result.returncode == 0 and result.stdout:
                return result.stdout
        except InterruptedError:
            return None
        except OSError as e:
            logger.warning(f"ffmpeg 抽帧失败 {file_path}: {e}")
        return None

    @staticmethod
    def _qlmanage_frame(file_path: str, size: int, cancel_check=None) -> bytes | None:
        """用 macOS 系统 QuickLook 生成视频缩略图（qlmanage，无需安装 ffmpeg）。

        qlmanage 输出与源文件同名（<basename>.png）到指定目录，
        再用 Pillow 缩放到目标尺寸并统一编码为 PNG。
        """
        if platform.system() != "Darwin":
            return None
        if cancel_check is not None and cancel_check():
            return None
        out_dir = tempfile.mkdtemp(prefix="dit_thumb_")
        try:
            result = ThumbnailService._run_tool(
                ["qlmanage", "-t", "-s", str(size), "-o", out_dir, file_path],
                timeout=30,
                cancel_check=cancel_check,
            )
            if result is None or result.returncode != 0:
                return None
            png = Path(out_dir) / (Path(file_path).name + ".png")
            if not png.exists():
                candidates = list(Path(out_dir).glob("*.png"))
                png = candidates[0] if len(candidates) == 1 else png
            if not png.exists():
                return None
            from PIL import Image

            with Image.open(png) as img:
                return ThumbnailService._to_png(img, size)
        except InterruptedError:
            return None
        except OSError as e:
            logger.debug(f"QuickLook 抽帧失败 {file_path}: {e}")
            return None
        finally:
            shutil.rmtree(out_dir, ignore_errors=True)

    @staticmethod
    def _run_tool(command, timeout, cancel_check=None):
        """运行外部抽帧工具，支持超时/取消时终止整个进程组。"""
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []

        def pump(stream, sink: list[bytes]) -> None:
            try:
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    sink.append(chunk)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    stream.close()
                except OSError:
                    pass

        readers = [
            threading.Thread(
                target=pump, args=(process.stdout, stdout_chunks), daemon=True
            ),
            threading.Thread(
                target=pump, args=(process.stderr, stderr_chunks), daemon=True
            ),
        ]
        for reader in readers:
            reader.start()

        deadline = time.monotonic() + timeout

        def kill_process() -> None:
            if os.name != "nt":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()

        timed_out = False
        cancelled = False
        while process.poll() is None:
            if cancel_check is not None and cancel_check():
                cancelled = True
                kill_process()
                break
            if time.monotonic() >= deadline:
                timed_out = True
                kill_process()
                break
            time.sleep(0.05)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            kill_process()
            process.wait(timeout=2)
        for reader in readers:
            reader.join(timeout=1)
        if cancelled:
            raise InterruptedError("缩略图生成已取消")
        if timed_out:
            raise OSError("视频缩略图工具超时")
        return subprocess.CompletedProcess(
            command,
            process.returncode,
            b"".join(stdout_chunks),
            b"".join(stderr_chunks),
        )

    @staticmethod
    def _av_frame(file_path: str, size: int, cancel_check=None) -> bytes | None:
        """用 PyAV（正式依赖 av）解码视频首帧为缩略图（先 seek 到第 1 秒）。"""
        try:
            import av
        except ImportError:
            return None
        try:
            if cancel_check is not None and cancel_check():
                return None
            with av.open(file_path) as container:
                stream = next(s for s in container.streams if s.type == "video")
                try:
                    time_base = stream.time_base
                    if time_base is not None and float(time_base) > 0:
                        container.seek(int(1 / float(time_base)), stream=stream)
                except (AttributeError, TypeError, ValueError, ZeroDivisionError):
                    pass
                for frame in container.decode(stream):
                    if cancel_check is not None and cancel_check():
                        return None
                    img = frame.to_image()
                    break
                else:
                    return None
            return ThumbnailService._to_png(img, size)
        except Exception as e:
            logger.debug(f"PyAV 抽帧失败 {file_path}: {e}")
            return None


class _ThumbnailWorker(QRunnable):
    """缩略图生成任务：在 QThreadPool 中执行，完成后发信号。"""

    def __init__(self, service, cache_key, file_path, asset_type, size, cache_file):
        super().__init__()
        self._service = service
        self._cache_key = cache_key
        self._file_path = file_path
        self._asset_type = asset_type
        self._size = size
        self._cache_file = cache_file
        self._cancelled = threading.Event()

    def cancel(self):
        self._cancelled.set()

    @Slot()
    def run(self):
        try:
            if self._cancelled.is_set():
                return
            data = self._service._generate(
                self._file_path,
                self._asset_type,
                self._size,
                cancel_check=self._cancelled.is_set,
            )
            if data is None or self._cancelled.is_set():
                return
            request_key = (self._cache_key, self._size)
            with self._service._inflight_lock:
                generation = self._service._worker_generations.get(request_key)
                if generation is not None and generation < self._service._generation:
                    return
            # 写缓存（失败仅记日志，不影响功能）
            try:
                self._cache_file.write_bytes(data)
            except OSError as e:
                logger.warning(f"缩略图缓存写入失败 {self._cache_file}: {e}")
            if not self._cancelled.is_set():
                self._service._thumbnail_bytes_ready.emit(self._cache_key, data)
        finally:
            with self._service._inflight_lock:
                request_key = (self._cache_key, self._size)
                self._service._inflight.discard(request_key)
                self._service._workers.pop(request_key, None)
                self._service._worker_generations.pop(request_key, None)
