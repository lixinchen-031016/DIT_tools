"""ps-skill 插件桥接：定位内置/外置技能资源与运行环境，并执行 psraw 命令。

本模块只做「发现环境 + 调用外部脚本」的薄封装，不包含业务界面逻辑：
- ``RawToJpgService`` 通过 ps-skill 的可选导出扩展调用 Adobe Camera Raw；
- ``PhotoAdjustService`` 通过 ps-skill 核心流程写入/更新 XMP sidecar。

设计要点：
- 外部 ``PS_SKILL_DIR`` / 设置目录可以覆盖内置插件资源，便于升级或定制；
- 核心脚本只依赖 Python 标准库，优先用当前解释器（开发态），冻结态退回系统
  ``python3``/``python``，并要求版本 >= 3.10（ps-skill 的兼容性约定）；
- 所有子进程调用都带超时，错误信息交给调用方转成中文可操作提示。
"""

from __future__ import annotations

import errno
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from DITWorkstation.App import config
from DITWorkstation.Plugins import get_plugin

# 与 ps-skill/scripts/psraw.py 的 RAW_EXTENSIONS 保持一致（并集见
# supported_raw_extensions，会再合并应用自身 config.raw_extensions）。
PS_SKILL_RAW_EXTENSIONS = frozenset(
    {
        ".3fr",
        ".arw",
        ".cr2",
        ".cr3",
        ".dng",
        ".erf",
        ".fff",
        ".iiq",
        ".kdc",
        ".mef",
        ".mos",
        ".mrw",
        ".nef",
        ".nrw",
        ".orf",
        ".pef",
        ".raf",
        ".raw",
        ".rw2",
        ".rwl",
        ".sr2",
        ".srf",
        ".srw",
        ".x3f",
    }
)

# ps-skill 核心必需文件；导出扩展仅在 RAW → JPG 场景额外校验。
_CORE_REQUIRED_FILES = ("scripts/psraw.py",)
_EXPORT_REQUIRED_FILES = (
    "scripts/psraw.py",
    "extensions/export/psraw_export.py",
)

# 解释器版本检测结果缓存（按候选路径），避免界面刷新反复起子进程。
_PYTHON_VERSION_CACHE: dict[str, bool] = {}

# ps-skill 要求 Python 3.10+；检测脚本保持单行便于诊断。
_PYTHON_VERSION_SNIPPET = (
    "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"
)


class PsSkillError(RuntimeError):
    """ps-skill 不可用或执行失败时抛出的用户可读错误。"""


def photoshop_error_message(error: Exception) -> str:
    message = str(error)
    if "-1743" in message:
        return (
            "macOS 未允许本程序控制 Photoshop。请在“系统设置 → 隐私与安全性 → 自动化”"
            "允许启动本程序的应用控制 Adobe Photoshop，然后重试。"
        )
    if "-1712" in message or isinstance(error, subprocess.TimeoutExpired):
        return (
            "Photoshop 脚本响应超时。请完成并关闭已打开的 Camera Raw、"
            "文件选择或其他提示对话框，然后重试。"
        )
    if "不允许辅助访问" in message or "not allowed assistive access" in message:
        return (
            "macOS 阻止了 Camera Raw 窗口自动化。请在“系统设置 → 隐私与安全性”"
            "检查启动本程序的应用的辅助功能和自动化权限。原始错误：" + message
        )
    return message


def publish_jpeg(temporary: Path, destination: Path, overwrite: bool) -> None:
    """提交已完成的 JPG，默认独占创建，覆盖时原子替换。"""
    if overwrite:
        os.replace(temporary, destination)
        return
    try:
        os.link(temporary, destination)
    except OSError as error:
        if error.errno not in {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP}:
            raise
        with destination.open("xb") as target:
            try:
                with temporary.open("rb") as source:
                    shutil.copyfileobj(source, target)
            except Exception:
                destination.unlink(missing_ok=True)
                raise


def supported_raw_extensions() -> frozenset[str]:
    """返回应用与 ps-skill 共同支持的 RAW 扩展名（全部小写、带点）。"""
    configured = {
        str(ext).lower() if str(ext).startswith(".") else f".{str(ext).lower()}"
        for ext in getattr(config, "raw_extensions", []) or []
    }
    return PS_SKILL_RAW_EXTENSIONS | configured


def is_valid_ps_skill_dir(
    path: str | os.PathLike[str] | None, *, require_export: bool = False
) -> bool:
    """校验目录是否为结构完整的 ps-skill 目录。"""
    if not path:
        return False
    root = Path(path).expanduser()
    if not root.is_dir():
        return False
    required = _EXPORT_REQUIRED_FILES if require_export else _CORE_REQUIRED_FILES
    return all((root / rel).is_file() for rel in required)


def resolve_ps_skill_dir(
    explicit: str | os.PathLike[str] | None = None,
    *,
    require_export: bool = False,
) -> Path | None:
    """按「显式参数 → PS_SKILL_DIR → config.ps_skill_dir → 内置插件 → ~/Pictures/ps-skill」
    的优先级解析 ps-skill 目录；均无效时返回 None。
    """
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_dir = os.environ.get("PS_SKILL_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    configured = str(getattr(config, "ps_skill_dir", "") or "").strip()
    if configured:
        candidates.append(Path(configured).expanduser())
    # PyInstaller 将插件数据放在 _MEIPASS/DITWorkstation/Plugins/ps_skill。
    # 开发态从包目录的同级 DITWorkstation/Plugins/ps_skill 读取。
    plugin = get_plugin("adobe.ps_skill")
    bundle_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    if plugin is not None:
        candidates.append(bundle_root.joinpath(*plugin.resource_package.split(".")))
    candidates.append(Path.home() / "Pictures" / "ps-skill")

    for candidate in candidates:
        if is_valid_ps_skill_dir(candidate, require_export=require_export):
            return candidate.resolve()
    return None


def find_photoshop(explicit: str | os.PathLike[str] | None = None) -> Path | None:
    """定位 Adobe Photoshop（与 ps-skill find_photoshop 的搜索顺序保持一致）。"""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    for key in ("PHOTOSHOP_EXE", "PHOTOSHOP_APP"):
        value = os.environ.get(key, "").strip()
        if value:
            candidates.append(Path(value).expanduser())

    if platform.system() == "Darwin":
        candidates.extend(sorted(Path("/Applications").glob("Adobe Photoshop*.app")))
        candidates.extend(
            sorted(Path("/Applications").glob("Adobe Photoshop */Adobe Photoshop*.app"))
        )
    elif platform.system() == "Windows":
        roots = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
        ]
        for root in roots:
            if root.is_dir():
                candidates.extend(
                    sorted(root.glob("Adobe/Adobe Photoshop */Photoshop.exe"))
                )
                candidates.extend(
                    sorted(root.glob("Adobe/Adobe Photoshop*/Photoshop.exe"))
                )

    for candidate in candidates:
        if candidate.exists():
            return candidate.resolve()
    return None


def _python_version_ok(
    candidate: str, runner=None, *, system: str | None = None
) -> bool:
    """检测候选解释器是否可执行且满足 Python >= 3.10（结果按路径缓存）。"""
    cached = _PYTHON_VERSION_CACHE.get(candidate)
    if cached is not None:
        return cached
    run = runner or subprocess.run
    ok = False
    try:
        proc = run(
            [candidate, "-c", _PYTHON_VERSION_SNIPPET],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        ok = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    _PYTHON_VERSION_CACHE[candidate] = ok
    return ok


def resolve_ps_python(
    explicit: str | os.PathLike[str] | None = None,
    *,
    system: str | None = None,
    which=None,
    runner=None,
) -> str | None:
    """解析可运行 ps-skill 脚本的 Python 3.10+ 解释器。

    顺序：显式参数 → ``PS_SKILL_PYTHON`` → 非冻结态 ``sys.executable`` →
    PATH 中的 ``python3``/``python`` → macOS ``/usr/bin/python3``。
    冻结态（PyInstaller）下 ``sys.executable`` 是应用本身，不能当解释器使用。
    """
    current_system = system or platform.system()
    lookup = which or shutil.which
    candidates: list[str] = []

    if explicit:
        candidates.append(str(Path(explicit).expanduser()))
    env_python = os.environ.get("PS_SKILL_PYTHON", "").strip()
    if env_python:
        candidates.append(env_python)
    if not getattr(sys, "frozen", False):
        candidates.append(sys.executable)
    for name in ("python3", "python"):
        found = lookup(name)
        if found:
            candidates.append(found)
    if current_system == "Darwin":
        candidates.append("/usr/bin/python3")

    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if _python_version_ok(candidate, runner=runner, system=current_system):
            return candidate
    return None


def run_command(
    cmd: list[str],
    *,
    timeout: float,
    runner=None,
) -> subprocess.CompletedProcess:
    """统一执行外部命令（UTF-8 文本输出、不抛 CalledProcessError）。"""
    run = runner or subprocess.run
    return run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def summarize_process_error(proc: subprocess.CompletedProcess | None) -> str:
    """从子进程结果中提取一条紧凑的中文错误摘要。"""
    if proc is None:
        return "未获得子进程结果"
    raw = (proc.stderr or "").strip() or (proc.stdout or "").strip()
    if not raw:
        return f"进程退出码 {proc.returncode}"
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    message = lines[-1] if lines else raw
    for prefix in ("错误：", "错误:", "psraw：错误：", "psraw-export：错误："):
        if message.startswith(prefix):
            message = message[len(prefix) :].strip()
            break
    if len(message) > 300:
        message = message[:297] + "…"
    return message or f"进程退出码 {proc.returncode}"


def scan_raw_files(
    folder: str | os.PathLike[str],
    *,
    recursive: bool = False,
) -> list[Path]:
    """扫描 RAW 文件，排序规则与 ps-skill ``iter_raw_files`` 一致（casefold）。

    排序一致是「按 start/limit 定位单个文件」能正确命中目标的前提。
    """
    root = Path(folder).expanduser()
    extensions = supported_raw_extensions()
    pattern = "**/*" if recursive else "*"
    files = [
        path
        for path in root.glob(pattern)
        if path.is_file() and path.suffix.lower() in extensions
    ]
    return sorted(files, key=lambda path: str(path).casefold())


class RawToJpgService:
    """单张 RAW 转 JPG。优先使用 ps-skill/Camera Raw，失败时使用 rawpy。"""

    def convert(
        self,
        raw_file: str | os.PathLike[str],
        output_dir: str | os.PathLike[str],
        *,
        adjustments: dict[str, int | float] | None = None,
        auto_tone: bool = True,
        quality: int = 90,
        overwrite: bool = False,
    ) -> dict:
        from DITWorkstation.Utils import logger

        raw_path = Path(raw_file).expanduser().resolve()
        output_root = Path(output_dir).expanduser().resolve()
        if (
            not raw_path.is_file()
            or raw_path.suffix.lower() not in supported_raw_extensions()
        ):
            raise PsSkillError("请选择有效的 RAW 照片文件。")
        if not 1 <= int(quality) <= 100:
            raise PsSkillError("JPG 质量范围为 1–100。")
        output_root.mkdir(parents=True, exist_ok=True)
        output_path = output_root / f"{raw_path.stem}.jpg"
        if output_path.exists() and not overwrite:
            raise PsSkillError(f"输出文件已存在：{output_path}")

        adjustments = adjustments or {}
        skill = resolve_ps_skill_dir(require_export=platform.system() != "Darwin")
        python = resolve_ps_python() if skill else None
        photoshop = find_photoshop() if skill and python else None
        fallback_reason = ""
        # 最新 ps-skill 将 DNG 排除在 sidecar 流程外，因为 Adobe 将其编辑
        # 设置嵌入 DNG。不要让 psraw 的“跳过 DNG”被误判成手动参数已应用。
        is_dng = raw_path.suffix.lower() == ".dng"
        if is_dng:
            fallback_reason = "ps-skill 不通过 XMP sidecar 调整 DNG，已按 skill 兼容约定切换 rawpy 导出"
        if skill and python and photoshop and not is_dng:
            try:
                applied = self._export_with_skill(
                    skill,
                    python,
                    raw_path,
                    output_root,
                    output_path,
                    adjustments,
                    auto_tone,
                    quality,
                    overwrite,
                )
                logger.info(
                    f"RAW 转 JPG 成功: source={raw_path} output={output_path} "
                    f"backend=Photoshop Camera Raw quality={quality}"
                )
                return {
                    "status": "success",
                    "output": str(output_path),
                    "backend": "photoshop",
                    "auto_tone": auto_tone,
                    "applied_adjustments": applied or adjustments,
                }
            except Exception as exc:
                fallback_reason = photoshop_error_message(exc)
                logger.warning(
                    f"Photoshop/ps-skill 导出失败，切换 rawpy 回退: "
                    f"source={raw_path} reason={fallback_reason}"
                )

        reason = (
            "ps-skill 或 Photoshop 不可用"
            if not (skill and python and photoshop)
            else "Camera Raw 导出失败"
        )
        reason = fallback_reason or reason
        logger.info(f"RAW 转 JPG 使用 rawpy 回退: source={raw_path} reason={reason}")
        self._export_with_rawpy(
            raw_path, output_path, adjustments, quality, overwrite, auto_tone=auto_tone
        )
        logger.info(
            f"RAW 转 JPG 成功: source={raw_path} output={output_path} "
            f"backend=rawpy quality={quality}"
        )
        return {
            "status": "success",
            "output": str(output_path),
            "backend": "rawpy",
            "fallback_reason": reason,
            "auto_tone": auto_tone,
            "automatic_per_photo": auto_tone,
            "applied_adjustments": adjustments,
        }

    def convert_many(
        self,
        raw_files: list[str | os.PathLike[str]],
        output_dir: str | os.PathLike[str],
        *,
        adjustments: dict[str, int | float] | None = None,
        auto_tone: bool = True,
        quality: int = 90,
        overwrite: bool = False,
        progress_callback=None,
        cancel_check=None,
    ) -> dict:
        """逐张导出多张 RAW，共享手动参数并对每张照片独立运行自动调整。"""
        files = [Path(path).expanduser().resolve() for path in raw_files]
        if not files:
            raise PsSkillError("请至少选择一张 RAW 照片。")
        output_root = Path(output_dir).expanduser().resolve()
        output_root.mkdir(parents=True, exist_ok=True)
        results = []
        total = len(files)
        for index, raw_path in enumerate(files, start=1):
            if cancel_check and cancel_check():
                raise InterruptedError("批量 RAW 转 JPG 已取消。")
            if progress_callback:
                progress_callback(
                    str(raw_path),
                    (index - 1) / total,
                    f"正在处理 {index}/{total}：{raw_path.name}",
                )
            destination = output_root / f"{raw_path.stem}.jpg"
            if destination.exists() and not overwrite:
                results.append(
                    {
                        "source": str(raw_path),
                        "output": str(destination),
                        "status": "skipped",
                        "message": "输出文件已存在",
                    }
                )
                continue
            try:
                result = self.convert(
                    raw_path,
                    output_root,
                    adjustments=adjustments,
                    auto_tone=auto_tone,
                    quality=quality,
                    overwrite=overwrite,
                )
                results.append({"source": str(raw_path), **result})
            except Exception as error:
                results.append(
                    {
                        "source": str(raw_path),
                        "output": str(destination),
                        "status": "error",
                        "message": str(error),
                    }
                )
            if progress_callback:
                progress_callback(
                    str(raw_path),
                    index / total,
                    f"已处理 {index}/{total}：{raw_path.name}",
                )
        return {
            "status": "success",
            "total": total,
            "succeeded": sum(item["status"] == "success" for item in results),
            "skipped": sum(item["status"] == "skipped" for item in results),
            "failed": sum(item["status"] == "error" for item in results),
            "results": results,
        }

    def auto_adjust(self, raw_file: str | os.PathLike[str]) -> dict:
        """让 ACR 分析单张 RAW，返回可继续手动编辑的实际数值。"""
        from DITWorkstation.Services.photoshop_camera_raw import render_camera_raw
        from DITWorkstation.Utils import logger

        raw_path = Path(raw_file).expanduser().resolve()
        if (
            not raw_path.is_file()
            or raw_path.suffix.lower() not in supported_raw_extensions()
        ):
            raise PsSkillError("请选择有效的 RAW 照片文件。")
        if platform.system() != "Darwin":
            raise PsSkillError("ACR 自动数值读取当前支持 macOS Photoshop。")
        skill = resolve_ps_skill_dir()
        python = resolve_ps_python() if skill else None
        if not skill or not python:
            raise PsSkillError(
                "未找到可用的 ps-skill 或 Python 3.10+，无法读取 ACR 自动数值。"
            )
        try:
            with tempfile.TemporaryDirectory(prefix="dit-acr-auto-") as name:
                staged = self._prepare_raw(
                    skill, python, raw_path, Path(name), {}, True
                )
                values = self._read_acr_values(render_camera_raw(staged))
        except Exception as error:
            message = photoshop_error_message(error)
            logger.warning(f"ACR 自动调整失败: source={raw_path} reason={message}")
            raise PsSkillError(message) from error
        if not values:
            raise PsSkillError(
                "Photoshop 未返回 ACR 自动调整数值，请检查 Camera Raw 版本。"
            )
        logger.info(f"ACR 自动调整成功: source={raw_path} values={json.dumps(values)}")
        return {"status": "success", "backend": "photoshop", "adjustments": values}

    @staticmethod
    def _read_acr_values(metadata: str) -> dict:
        fields = {
            "exposure": "Exposure2012",
            "contrast": "Contrast2012",
            "highlights": "Highlights2012",
            "shadows": "Shadows2012",
            "whites": "Whites2012",
            "blacks": "Blacks2012",
            "clarity": "Clarity2012",
            "vibrance": "Vibrance",
            "saturation": "Saturation",
            "temperature": "Temperature",
            "tint": "Tint",
        }
        root = ET.fromstring(metadata)
        namespace = "{http://ns.adobe.com/camera-raw-settings/1.0/}"
        attributes = {}
        for node in root.iter():
            attributes.update(node.attrib)
            if node.text:
                attributes[node.tag] = node.text
        return {
            key: float(attributes[namespace + field])
            for key, field in fields.items()
            if namespace + field in attributes
        }

    @staticmethod
    def _prepare_raw(skill, python, raw_path, temp_root, adjustments, auto_tone):
        staged_raw = temp_root / raw_path.name
        shutil.copy2(raw_path, staged_raw)
        sidecar = staged_raw.with_suffix(".xmp")
        source_sidecar = raw_path.with_suffix(".xmp")
        if source_sidecar.is_file():
            shutil.copy2(source_sidecar, sidecar)
        command = [
            python,
            str(skill / "scripts/psraw.py"),
            "apply",
            "--folder",
            str(temp_root),
            "--preset",
            "none",
            "--target",
            "camera-raw",
            "--no-auto",
            "--no-protect-detail",
        ]
        proc = run_command(command, timeout=120)
        if proc.returncode:
            raise PsSkillError(summarize_process_error(proc))
        # Auto 重新计算色调数值，避免继承基线或已有手动色调值。
        if auto_tone:
            ET.register_namespace("rdf", "http://www.w3.org/1999/02/22-rdf-syntax-ns#")
            ET.register_namespace("crs", "http://ns.adobe.com/camera-raw-settings/1.0/")
            ET.register_namespace("x", "adobe:ns:meta/")
            tree = ET.parse(sidecar)
            namespace = "{http://ns.adobe.com/camera-raw-settings/1.0/}"
            tone_fields = (
                "Exposure2012",
                "Contrast2012",
                "Highlights2012",
                "Shadows2012",
                "Whites2012",
                "Blacks2012",
                "Vibrance",
                "Saturation",
                "AutoToneDigest",
                "AutoToneDigestPV2",
                "AutoToneDigestNoSat",
            )
            for node in tree.iter():
                for field in tone_fields:
                    node.attrib.pop(namespace + field, None)
                for child in list(node):
                    if child.tag in {namespace + field for field in tone_fields}:
                        node.remove(child)
            tree.write(
                sidecar,
                encoding="utf-8",
                xml_declaration=True,
                short_empty_elements=False,
            )
        adjust = [
            python,
            str(skill / "scripts/psraw.py"),
            "adjust",
            "--folder",
            str(temp_root),
            "--target",
            "camera-raw",
        ]
        adjust.extend(["--set", f"auto_tone={str(auto_tone).lower()}"])
        for key, value in adjustments.items():
            adjust.extend(["--set", f"{key}={value}"])
        proc = run_command(adjust + ["--dry-run"], timeout=120)
        if proc.returncode:
            raise PsSkillError(summarize_process_error(proc))
        proc = run_command(adjust, timeout=120)
        if proc.returncode:
            raise PsSkillError(summarize_process_error(proc))
        return staged_raw

    @staticmethod
    def _export_with_skill(
        skill,
        python,
        raw_path,
        output_root,
        output_path,
        adjustments,
        auto_tone,
        quality,
        overwrite,
    ):
        from DITWorkstation.Utils import logger

        with tempfile.TemporaryDirectory(prefix="dit-raw-jpg-") as temp_name:
            temp_root = Path(temp_name)
            skill_output = temp_root / "export"
            skill_output.mkdir()
            staged_raw = RawToJpgService._prepare_raw(
                skill,
                python,
                raw_path,
                temp_root,
                {} if auto_tone and platform.system() == "Darwin" else adjustments,
                auto_tone,
            )
            if platform.system() == "Darwin":
                from DITWorkstation.Services.photoshop_camera_raw import (
                    render_camera_raw,
                )

                generated = skill_output / "render.tif"
                metadata = render_camera_raw(staged_raw, generated)
                values = RawToJpgService._read_acr_values(metadata)
                if auto_tone and adjustments:
                    # 将 ACR 实算数值固定下来，再按绝对值应用手动调整。
                    staged_raw.with_suffix(".xmp").write_text(
                        metadata, encoding="utf-8"
                    )
                    adjust = [
                        python,
                        str(skill / "scripts/psraw.py"),
                        "adjust",
                        "--folder",
                        str(temp_root),
                        "--set",
                        "auto_tone=false",
                    ]
                    for key, value in adjustments.items():
                        adjust.extend(["--set", f"{key}={value}"])
                    proc = run_command(adjust, timeout=120)
                    if proc.returncode:
                        raise PsSkillError(summarize_process_error(proc))
                    metadata = render_camera_raw(staged_raw, generated)
                    values = RawToJpgService._read_acr_values(metadata)
                RawToJpgService._reencode_jpeg(
                    generated, output_path, quality, overwrite
                )
                logger.info(
                    f"ACR 脚本导出: auto_tone={auto_tone} values={json.dumps(values)}"
                )
                return values
            export = [
                python,
                str(skill / "extensions/export/psraw_export.py"),
                "--folder",
                str(temp_root),
                "--output",
                str(skill_output),
            ]
            if overwrite:
                export.append("--overwrite")
            proc = run_command(export, timeout=900)
            if proc.returncode:
                raise PsSkillError(summarize_process_error(proc))
            generated = skill_output / _expected_export_name(raw_path)
            try:
                if not generated.is_file():
                    raise PsSkillError("Camera Raw 未生成预期 JPG 文件。")
                RawToJpgService._reencode_jpeg(
                    generated, output_path, quality, overwrite
                )
            finally:
                if generated != output_path and generated.exists():
                    generated.unlink()
            logger.info(
                f"ps-skill adjustments applied: {json.dumps(adjustments, ensure_ascii=False)}"
            )

    @staticmethod
    def _reencode_jpeg(source, destination, quality, overwrite):
        from PIL import Image

        if destination.exists() and not overwrite:
            raise PsSkillError(f"输出文件已存在：{destination}")
        handle, temporary = tempfile.mkstemp(
            prefix=f".{destination.stem}-", suffix=".jpg", dir=destination.parent
        )
        os.close(handle)
        temp_path = Path(temporary)
        try:
            with Image.open(source) as image:
                image.convert("RGB").save(
                    temp_path,
                    "JPEG",
                    quality=int(quality),
                    optimize=True,
                    icc_profile=image.info.get("icc_profile"),
                )
            publish_jpeg(temp_path, destination, overwrite)
        finally:
            if temp_path.exists():
                temp_path.unlink()

    @staticmethod
    def _export_with_rawpy(
        raw_path, output_path, adjustments, quality, overwrite, *, auto_tone=True
    ):
        import numpy as np
        import rawpy
        from PIL import Image, ImageEnhance

        if output_path.exists() and not overwrite:
            raise PsSkillError(f"输出文件已存在：{output_path}")
        try:
            exposure = float(adjustments.get("exposure", 0))
            rawpy_exposure = max(-2.0, min(3.0, exposure))
            with rawpy.imread(str(raw_path)) as raw:
                rgb = raw.postprocess(
                    output_bps=8,
                    use_camera_wb=True,
                    no_auto_bright=not auto_tone,
                    exp_shift=2.0**rawpy_exposure,
                )
            pixels = np.asarray(rgb, dtype=np.float32) / 255.0
            residual_exposure = exposure - rawpy_exposure
            if residual_exposure:
                pixels *= 2.0**residual_exposure
            temperature = float(adjustments.get("temperature", 5500))
            if "temperature" in adjustments:
                warmth = max(-0.35, min(0.35, (temperature - 5500) / 20000))
                pixels[:, :, 0] *= 1.0 + warmth
                pixels[:, :, 2] *= 1.0 - warmth
            if "tint" in adjustments:
                tint = float(adjustments["tint"])
                pixels[:, :, 1] *= 1.0 + max(-0.3, min(0.3, tint / 500))

            luminance = (
                pixels[:, :, 0] * 0.2126
                + pixels[:, :, 1] * 0.7152
                + pixels[:, :, 2] * 0.0722
            )
            for key, mask in (
                ("highlights", np.clip((luminance - 0.45) / 0.55, 0, 1) ** 2),
                ("shadows", np.clip((0.55 - luminance) / 0.55, 0, 1) ** 2),
                ("whites", np.clip((luminance - 0.72) / 0.28, 0, 1) ** 2),
                ("blacks", np.clip((0.28 - luminance) / 0.28, 0, 1) ** 2),
            ):
                value = float(adjustments.get(key, 0)) / 100
                pixels += (mask * value * 0.25)[:, :, None]
            pixels = np.clip(pixels, 0, 1)
            image = Image.fromarray((pixels * 255).astype(np.uint8))
            for key, enhancer in (
                ("contrast", ImageEnhance.Contrast),
                ("clarity", ImageEnhance.Contrast),
                ("saturation", ImageEnhance.Color),
                ("vibrance", ImageEnhance.Color),
            ):
                value = float(adjustments.get(key, 0))
                if value:
                    weight = 0.5 if key in {"clarity", "vibrance"} else 1.0
                    image = enhancer(image).enhance(
                        max(0.0, 1.0 + value * weight / 100.0)
                    )
            if adjustments:
                from DITWorkstation.Utils import logger

                logger.warning(
                    "rawpy 回退采用近似色调曲线处理，效果可能与 Camera Raw 略有差异"
                )
            handle, temporary = tempfile.mkstemp(
                prefix=f".{output_path.stem}-", suffix=".jpg", dir=output_path.parent
            )
            os.close(handle)
            temp_path = Path(temporary)
            try:
                image.save(temp_path, "JPEG", quality=int(quality), optimize=True)
                publish_jpeg(temp_path, output_path, overwrite)
            finally:
                if temp_path.exists():
                    temp_path.unlink()
        except Exception as exc:
            raise PsSkillError(f"RAW 解码或 JPG 导出失败：{exc}") from exc


def _expected_export_name(raw_path: Path) -> str:
    """匹配 ps-skill Camera Raw 默认日期加原文件名的输出规则。"""
    import datetime as dt

    return f"{dt.datetime.fromtimestamp(raw_path.stat().st_mtime):%Y%m%d}{raw_path.stem}.jpg"
