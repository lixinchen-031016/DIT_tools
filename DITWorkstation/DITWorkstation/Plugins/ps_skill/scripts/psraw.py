#!/usr/bin/env python3
"""跨平台 Camera Raw / Lightroom Classic 共用的 XMP 批量调整流程。

双端策略：
- Camera Raw 与 Lightroom Classic 共用同一套 Camera Raw 渲染引擎和 crs: XMP 字段。
- 默认写入两端通用的无损 XMP sidecar（专有 RAW 格式），不写任何单端专有结构。
- 相机配置文件：Adobe Standard
- Upright/几何：关闭，不添加自动几何校正
- Adobe 预设：安装存在时使用 Polished Portrait（别名：精美人像）
- 其他处理参数沿用本地 ps-photo-mcp 工作流

差异只在“传输与操作路径”层处理：
- DNG 在 Lightroom Classic 中总是嵌入文件、不读 .xmp sidecar；默认跳过 DNG，
  仅显式 --include-dng 时才写入 sidecar（只适用于 Camera Raw 配置为 sidecar 的场景）。
- Lightroom Classic 额外搜索其预设目录；Camera Raw 使用共享 Settings 目录。
- crs:AutoTone 是 Camera Raw 的持久开关，Lightroom Classic 不保证持久化，报告中会提示。

sidecar 写入器不依赖第三方库，可在 macOS、Windows 和 Linux 上运行。
图片导出由 extensions/export/ 下的可选扩展单独提供（仅驱动 Photoshop Camera Raw）。
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

VERSION = "2.1.0"
DEFAULT_PROFILE = "Adobe Standard"
DEFAULT_UPRIGHT = "Off"
DEFAULT_PRESET = "Polished Portrait"
DEFAULT_WHITE_BALANCE = "As Shot"
DEFAULT_LUMINANCE_NOISE = 50
DEFAULT_TARGET = "auto"

PARAMETER_CATALOG_PATH = (
    Path(__file__).resolve().parents[1] / "references" / "parameter-catalog.json"
)

RAW_EXTENSIONS = {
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
# DNG 与 JPEG/TIFF/PSD 一样由 Adobe 应用把 XMP 嵌入文件本身：
# Lightroom Classic 不读取 DNG 的独立 .xmp sidecar；Camera Raw 默认也把设置写进 DNG。
# 因此默认走 sidecar 流程时跳过 DNG，只有显式 --include-dng 才处理。
EMBEDDED_ONLY_EXTENSIONS = {".dng"}
SIDECAR_EXTENSIONS = RAW_EXTENSIONS - EMBEDDED_ONLY_EXTENSIONS

# 目标应用别名（大小写、空格、下划线不敏感）。
TARGET_ALIASES = {
    "auto": "auto",
    "both": "auto",
    "dual": "auto",
    "camera-raw": "camera-raw",
    "cameraraw": "camera-raw",
    "acr": "camera-raw",
    "ps": "camera-raw",
    "photoshop": "camera-raw",
    "ps-acr": "camera-raw",
    "lightroom-classic": "lightroom-classic",
    "lr": "lightroom-classic",
    "lrc": "lightroom-classic",
    "lightroom": "lightroom-classic",
}
UNSUPPORTED_TARGET_ALIASES = {
    "lightroom-cloud",
    "lr-cloud",
    "lightroom-desktop",
    "lightroom-mobile",
    "lightroom-web",
    "lightroom-cc",
}

# 运行层能力画像；说明性差异矩阵存放在 references/parameter-catalog.json 的 targets 节点。
TARGET_PROFILES: dict[str, dict[str, Any]] = {
    "auto": {
        "id": "auto",
        "display_name": "双端兼容（Camera Raw + Lightroom Classic）",
        "sidecar_transport": "专有 RAW 同目录 <文件名>.xmp",
        "dng_sidecar": "skipped_by_default",
        "auto_tone_persisted": "camera_raw_native_lightroom_advisory",
        "shared_fields_only": True,
        "notes": "只写入两端共享的根级 crs: 标量字段；Camera Raw 与 Lightroom Classic 都能读取。",
    },
    "camera-raw": {
        "id": "camera-raw",
        "display_name": "Photoshop 内置 Camera Raw (ACR)",
        "sidecar_transport": "专有 RAW 同目录 <文件名>.xmp",
        "dng_sidecar": "preference_dependent",
        "auto_tone_persisted": "native",
        "shared_fields_only": True,
        "read_path": "在 Photoshop 或 Bridge 中打开 RAW 时自动读取同目录 sidecar；需把 Camera Raw 首选项的“将图像设置存储于”设为“附属 .XMP 文件”。",
        "write_path": "在 Camera Raw 中调整后点“完成/存储”会写回 sidecar；Camera Raw 滤镜（滤镜 > Camera Raw 滤镜）作用于像素图层，不读取 RAW sidecar。",
        "notes": "原生识别 knobs；局部蒙版/修复/画笔等结构化数据不在标量参数支持范围。",
    },
    "lightroom-classic": {
        "id": "lightroom-classic",
        "display_name": "Lightroom Classic",
        "sidecar_transport": "专有 RAW 同目录 <文件名>.xmp",
        "dng_sidecar": "unsupported",
        "auto_tone_persisted": "advisory",
        "shared_fields_only": True,
        "read_path": "新照片在导入时自动读取 sidecar；已导入照片需在“图库”模块执行“元数据 > 从文件读取元数据”，Lightroom Classic 不会自动重读外部 sidecar 变更。",
        "write_path": "目录数据库（.lrcat）是权威来源；只有“目录设置 > 元数据 > 自动将更改写入 XMP”或“元数据 > 将元数据保存到文件”才会回写 sidecar。LrC 15.0+ 对含蒙版/AI 的重编辑会另建 .acr sidecar，需与 .xmp 一并保留。",
        "notes": "与 Camera Raw 共享渲染引擎与 crs: 字段；DNG 的设置嵌入文件本身，sidecar 无效；无持久 crs:AutoTone 属性。",
    },
}

PRESET_ALIASES = {
    "精美人像": DEFAULT_PRESET,
    "polished portrait": DEFAULT_PRESET,
    "polished": DEFAULT_PRESET,
    "精致人像": DEFAULT_PRESET,
}

UPRIGHT_VALUES = {
    "off": "0",
    "auto": "1",
    "full": "2",
    "level": "3",
    "vertical": "4",
    "guided": "5",
}

PROTECTION_CURVE = (
    ("0", "0, 5"),
    ("1", "32, 30"),
    ("2", "128, 130"),
    ("3", "220, 207"),
    ("4", "245, 227"),
    ("5", "255, 242"),
)
LINEAR_CURVE = (("0", "0, 0"), ("1", "255, 255"))

BASE_XMP = """<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="ps-skill 1.0">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"
   crs:PresetType="Normal"
   crs:Version="16.0"
   crs:CompatibleVersion="251658240"
   crs:ProcessVersion="11.0"
   crs:HasSettings="True">
   <crs:Name>
    <rdf:Alt>
     <rdf:li xml:lang="x-default">Adobe Standard Neutral Upright</rdf:li>
    </rdf:Alt>
   </crs:Name>
   <crs:ShortName>
    <rdf:Alt>
     <rdf:li xml:lang="x-default">Adobe Standard Neutral Upright</rdf:li>
    </rdf:Alt>
   </crs:ShortName>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
"""


class WorkflowError(RuntimeError):
    """用户可处理的流程错误。"""


class ChineseArgumentParser(argparse.ArgumentParser):
    """把 argparse 的常用帮助标题和错误提示显示为中文。"""

    def format_help(self) -> str:
        text = super().format_help()
        return (
            text.replace("usage:", "用法：")
            .replace("positional arguments:", "位置参数：")
            .replace("options:", "选项：")
            .replace("show this help message and exit", "显示帮助并退出")
        )

    def error(self, message: str) -> None:
        message = (
            message.replace("the following arguments are required", "缺少必需参数")
            .replace("invalid choice", "无效选项")
            .replace("expected one argument", "需要一个参数值")
        )
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}：错误：{message}\n")


def _run(
    args: list[str],
    *,
    timeout: int = 60,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        check=check,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def resolve_folder(value: str | os.PathLike[str] | None) -> Path:
    path = Path(value or ".").expanduser().resolve()
    if not path.is_dir():
        raise WorkflowError(f"文件夹不存在或不是目录：{path}")
    return path


def normalize_target(value: str | None) -> str:
    """把 --target 归一化为 auto / camera-raw / lightroom-classic。"""
    key = re.sub(r"[\s_]+", "-", str(value or DEFAULT_TARGET).strip().casefold())
    key = key.strip("-")
    if key in UNSUPPORTED_TARGET_ALIASES:
        raise WorkflowError(
            "Lightroom 云端版（Lightroom desktop / mobile / web）不把本地 XMP sidecar "
            "作为编辑设置的传输方式：云端编辑保存在云端目录，桌面版的“本地/Local”标签页"
            "才读写 sidecar。请改用 Lightroom Classic（--target lightroom-classic）"
            "或 Photoshop Camera Raw（--target camera-raw）。"
        )
    target = TARGET_ALIASES.get(key)
    if not target:
        raise WorkflowError(
            f"未知目标应用：{value!r}。可选：auto、camera-raw、lightroom-classic"
        )
    return target


def target_profile(target: str) -> dict[str, Any]:
    return dict(TARGET_PROFILES[normalize_target(target)])


def iter_raw_files(
    folder: Path,
    *,
    recursive: bool = False,
    include_dng: bool = False,
) -> list[Path]:
    """列出可走 sidecar 流程的 RAW；默认排除需要嵌入 XMP 的 DNG。"""
    allowed = RAW_EXTENSIONS if include_dng else SIDECAR_EXTENSIONS
    pattern = "**/*" if recursive else "*"
    files = (
        p for p in folder.glob(pattern) if p.is_file() and p.suffix.lower() in allowed
    )
    return sorted(files, key=lambda p: str(p).casefold())


def iter_dng_files(folder: Path, *, recursive: bool = False) -> list[Path]:
    pattern = "**/*" if recursive else "*"
    files = (
        p
        for p in folder.glob(pattern)
        if p.is_file() and p.suffix.lower() in EMBEDDED_ONLY_EXTENSIONS
    )
    return sorted(files, key=lambda p: str(p).casefold())


def sidecar_path(raw_path: Path) -> Path:
    return raw_path.with_suffix(".xmp")


def _xml_attr(value: Any) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _description_tag(text: str) -> tuple[int, int, str]:
    match = re.search(r"<rdf:Description\b[^>]*>", text, re.DOTALL)
    if not match:
        raise WorkflowError("不支持的 Camera Raw XMP：缺少 <rdf:Description>")
    return match.start(), match.end(), match.group(0)


def _remove_attrs(text: str, names: Iterable[str]) -> str:
    start, end, tag = _description_tag(text)
    for name in names:
        tag = re.sub(rf"\s+{re.escape(name)}=\"[^\"]*\"", "", tag)
    return text[:start] + tag + text[end:]


def _set_attrs(text: str, attrs: dict[str, str]) -> str:
    start, end, tag = _description_tag(text)
    for name, value in attrs.items():
        tag = re.sub(rf"\s+{re.escape(name)}=\"[^\"]*\"", "", tag)
        attr = f'{name}="{_xml_attr(value)}"'
        anchor = "   crs:HasSettings="
        position = tag.find(anchor)
        if position >= 0:
            line_start = tag.rfind("\n", 0, position) + 1
            tag = tag[:line_start] + "   " + attr + "\n" + tag[line_start:]
        else:
            tag = tag[:-1].rstrip() + "\n   " + attr + ">"
    return text[:start] + tag + text[end:]


def _tone_curve_xml(curve: tuple[tuple[str, str], ...]) -> str:
    points = "\n".join(f"     <rdf:li>{point}</rdf:li>" for _, point in curve)
    return (
        "   <crs:ToneCurvePV2012>\n"
        "    <rdf:Seq>\n"
        f"{points}\n"
        "    </rdf:Seq>\n"
        "   </crs:ToneCurvePV2012>"
    )


def _replace_tone_curve(text: str, protect_detail: bool) -> str:
    curve = PROTECTION_CURVE if protect_detail else LINEAR_CURVE
    xml = _tone_curve_xml(curve)
    if "<crs:ToneCurvePV2012>" in text:
        return re.sub(
            r"\s*<crs:ToneCurvePV2012>.*?</crs:ToneCurvePV2012>",
            "\n" + xml,
            text,
            count=1,
            flags=re.DOTALL,
        )
    close_idx = text.rfind("  </rdf:Description>")
    if close_idx < 0:
        raise WorkflowError("不支持的 Camera Raw XMP：缺少根节点结束标记")
    return text[:close_idx] + xml + "\n" + text[close_idx:]


def xmp_attributes(
    *,
    camera_profile: str = DEFAULT_PROFILE,
    upright: str = DEFAULT_UPRIGHT,
    auto_tone: bool = True,
    white_balance: str = DEFAULT_WHITE_BALANCE,
    luminance_noise: int = DEFAULT_LUMINANCE_NOISE,
    lens_profile_correction: bool = True,
    remove_chromatic_aberration: bool = True,
    protect_detail: bool = True,
) -> dict[str, str]:
    upright_key = str(upright).strip().casefold()
    upright_value = UPRIGHT_VALUES.get(
        upright_key,
        str(upright) if str(upright).isdigit() else "0",
    )
    attrs = {
        "crs:AlreadyApplied": "False",
        "crs:AutoTone": "True" if auto_tone else "False",
        "crs:WhiteBalance": white_balance,
        "crs:CameraProfile": camera_profile,
        "crs:LuminanceSmoothing": str(max(0, min(100, int(luminance_noise)))),
        "crs:LuminanceNoiseReductionDetail": "50",
        "crs:LuminanceNoiseReductionContrast": "0",
        "crs:ColorNoiseReduction": "25",
        "crs:LensProfileEnable": "1" if lens_profile_correction else "0",
        "crs:LensProfileSetup": "LensDefaults",
        "crs:AutoLateralCA": "1" if remove_chromatic_aberration else "0",
        "crs:PerspectiveUpright": upright_value,
        # Upright 关闭时，将所有显式几何变换归零。
        "crs:PerspectiveVertical": "0",
        "crs:PerspectiveHorizontal": "0",
        "crs:PerspectiveRotate": "0.0",
        "crs:PerspectiveScale": "100",
        "crs:PerspectiveAspect": "0",
        "crs:PerspectiveX": "0",
        "crs:PerspectiveY": "0",
    }
    if protect_detail:
        attrs.update(
            {
                "crs:Highlights2012": "-100",
                "crs:Shadows2012": "100",
                "crs:Whites2012": "-30",
                "crs:Blacks2012": "10",
                "crs:ToneCurveName2012": "Custom",
            }
        )
    else:
        attrs["crs:ToneCurveName2012"] = "Linear"
    return attrs


def default_settings(
    *,
    camera_profile: str = DEFAULT_PROFILE,
    upright: str = DEFAULT_UPRIGHT,
    auto_tone: bool = True,
    white_balance: str = DEFAULT_WHITE_BALANCE,
    luminance_noise: int = DEFAULT_LUMINANCE_NOISE,
    lens_profile_correction: bool = True,
    remove_chromatic_aberration: bool = True,
    protect_detail: bool = True,
) -> dict[str, Any]:
    return {
        "camera_profile": camera_profile,
        "upright": upright,
        "auto_tone": bool(auto_tone),
        "white_balance": white_balance,
        "luminance_noise": int(luminance_noise),
        "lens_profile_correction": bool(lens_profile_correction),
        "remove_chromatic_aberration": bool(remove_chromatic_aberration),
        "protect_detail": bool(protect_detail),
        "xmp": xmp_attributes(
            camera_profile=camera_profile,
            upright=upright,
            auto_tone=auto_tone,
            white_balance=white_balance,
            luminance_noise=luminance_noise,
            lens_profile_correction=lens_profile_correction,
            remove_chromatic_aberration=remove_chromatic_aberration,
            protect_detail=protect_detail,
        ),
    }


def settings_from_namespace(args: argparse.Namespace) -> dict[str, Any]:
    return default_settings(
        camera_profile=args.profile,
        upright=args.upright,
        auto_tone=args.auto,
        white_balance=args.white_balance,
        luminance_noise=args.luminance_noise,
        lens_profile_correction=args.lens_profile_correction,
        remove_chromatic_aberration=args.remove_chromatic_aberration,
        protect_detail=args.protect_detail,
    )


def _unique_paths(roots: Iterable[Path]) -> list[Path]:
    unique: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = str(root.expanduser().resolve())
        if key not in seen:
            seen.add(key)
            unique.append(Path(key))
    return unique


def camera_raw_settings_roots() -> list[Path]:
    """Camera Raw 与 Lightroom Classic 7.3+ 共享的 XMP 预设目录。"""
    roots: list[Path] = []
    env_roots = os.environ.get("CAMERA_RAW_SETTINGS_ROOTS", "")
    for item in env_roots.split(os.pathsep):
        if item.strip():
            roots.append(Path(item).expanduser())

    home = Path.home()
    if platform.system() == "Darwin":
        roots.extend(
            [
                Path("/Library/Application Support/Adobe/CameraRaw/Settings"),
                home / "Library/Application Support/Adobe/CameraRaw/Settings",
            ]
        )
    elif platform.system() == "Windows":
        for key in ("PROGRAMDATA", "APPDATA"):
            value = os.environ.get(key)
            if value:
                roots.append(Path(value) / "Adobe" / "CameraRaw" / "Settings")
        roots.append(home / "AppData" / "Roaming" / "Adobe" / "CameraRaw" / "Settings")
    else:
        roots.extend(
            [
                home / ".config" / "Adobe" / "CameraRaw" / "Settings",
                home / ".local" / "share" / "Adobe" / "CameraRaw" / "Settings",
            ]
        )
    return _unique_paths(roots)


def lightroom_legacy_preset_roots() -> list[Path]:
    """Lightroom Classic 历史/目录内预设目录（.lrtemplate 或随目录保存的 XMP）。"""
    roots: list[Path] = []
    env_roots = os.environ.get("LIGHTROOM_PRESET_ROOTS", "")
    for item in env_roots.split(os.pathsep):
        if item.strip():
            roots.append(Path(item).expanduser())

    home = Path.home()
    if platform.system() == "Darwin":
        base = home / "Library" / "Application Support" / "Adobe" / "Lightroom"
        roots.extend([base / "Develop Presets", base / "Settings"])
    elif platform.system() == "Windows":
        appdata = os.environ.get("APPDATA")
        if appdata:
            base = Path(appdata) / "Adobe" / "Lightroom"
            roots.extend([base / "Develop Presets", base / "Settings"])
    else:
        base = home / ".config" / "Adobe" / "Lightroom"
        roots.extend([base / "Develop Presets", base / "Settings"])
    return _unique_paths(roots)


def preset_search_roots(target: str = DEFAULT_TARGET) -> list[Path]:
    normalized = normalize_target(target)
    if normalized == "camera-raw":
        return camera_raw_settings_roots()
    # Lightroom Classic 7.3+ 直接读取共享 CameraRaw/Settings；同时兼容旧 Develop Presets 目录。
    return _unique_paths(
        [*lightroom_legacy_preset_roots(), *camera_raw_settings_roots()]
    )


def _preset_labels(path: Path) -> set[str]:
    labels = {path.stem}
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return labels
    for tag in ("Name", "ShortName", "Group"):
        match = re.search(
            rf"<crs:{tag}>.*?<rdf:li[^>]*>(.*?)</rdf:li>.*?</crs:{tag}>",
            text,
            re.DOTALL,
        )
        if match:
            label = re.sub(r"<[^>]+>", "", match.group(1)).strip()
            if label:
                labels.add(label)
    return labels


def resolve_preset(
    requested: str,
    *,
    target: str = DEFAULT_TARGET,
) -> tuple[Path | None, str]:
    cleaned = requested.strip()
    cleaned_key = cleaned.casefold()
    if cleaned_key in {"", "none", "off", "no", "false"}:
        return None, "disabled"

    as_path = Path(cleaned).expanduser()
    if as_path.is_file():
        if as_path.suffix.casefold() != ".xmp":
            raise WorkflowError(f"预设文件不是 XMP 文件：{as_path}")
        return as_path.resolve(), "file"

    if as_path.suffix.casefold() == ".xmp" or as_path.is_absolute():
        raise WorkflowError(f"预设文件不存在：{as_path}")

    wanted = PRESET_ALIASES.get(cleaned_key, cleaned)
    auto_mode = cleaned_key == "auto"
    if auto_mode:
        wanted = DEFAULT_PRESET
    wanted_key = wanted.casefold()

    search_roots = preset_search_roots(target)
    for root in search_roots:
        if not root.is_dir():
            continue
        found: list[tuple[int, Path]] = []
        for path in root.rglob("*.xmp"):
            labels = {label.casefold() for label in _preset_labels(path)}
            stem = path.stem.casefold()
            if stem == wanted_key or wanted_key in labels:
                found.append((0, path))
            elif wanted_key in stem or any(wanted_key in label for label in labels):
                found.append((1, path))
        if found:
            found.sort(key=lambda item: (item[0], str(item[1]).casefold()))
            return found[0][1].resolve(), "found"
    if auto_mode:
        return None, "not_found_fallback"
    roots = ", ".join(str(root) for root in search_roots)
    raise WorkflowError(
        f"未找到 Camera Raw / Lightroom Classic 预设 {requested!r}。"
        f"请显式传入 --preset 路径，或使用 --preset none。已搜索：{roots}"
    )


def resolve_template(value: str | None) -> Path | None:
    if not value:
        return None
    path = Path(value).expanduser().resolve()
    if not path.is_file():
        raise WorkflowError(f"模板 XMP 不存在：{path}")
    if path.suffix.casefold() != ".xmp":
        raise WorkflowError(f"模板不是 XMP 文件：{path}")
    return path


def build_sidecar_text(
    preset_path: Path | None,
    settings: dict[str, Any],
    *,
    template_path: Path | None = None,
) -> str:
    if preset_path:
        text = preset_path.read_text(encoding="utf-8")
    elif template_path:
        text = template_path.read_text(encoding="utf-8")
    else:
        text = BASE_XMP
    text = _remove_attrs(text, ("crs:CameraProfileDigest",))
    text = _set_attrs(text, settings["xmp"])
    text = _set_attrs(
        text,
        {
            "crs:HasSettings": "True",
            "crs:AlreadyApplied": "False",
        },
    )
    return _replace_tone_curve(text, bool(settings["protect_detail"]))


def write_atomic(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _attribute(text: str, name: str) -> str | None:
    match = re.search(rf"\b{re.escape(name)}=\"([^\"]*)\"", text)
    return match.group(1) if match else None


def _curve_points(text: str) -> list[str]:
    match = re.search(
        r"<crs:ToneCurvePV2012>.*?<rdf:Seq>(.*?)</rdf:Seq>.*?</crs:ToneCurvePV2012>",
        text,
        re.DOTALL,
    )
    if not match:
        return []
    return re.findall(r"<rdf:li>\s*([^<]+?)\s*</rdf:li>", match.group(1))


def inspect_sidecar(
    path: Path,
    *,
    expected: dict[str, Any] | None = None,
) -> dict[str, Any]:
    expected = expected or default_settings()
    text = path.read_text(encoding="utf-8")
    expected_attrs = expected["xmp"]
    found = {name: _attribute(text, name) for name in expected_attrs}
    issues = [
        f"{name}: expected {value!r}, found {found.get(name)!r}"
        for name, value in expected_attrs.items()
        if found.get(name) != value
    ]

    expected_curve = [
        point
        for _, point in (
            PROTECTION_CURVE if expected["protect_detail"] else LINEAR_CURVE
        )
    ]
    curve = _curve_points(text)
    if curve != expected_curve:
        issues.append(f"ToneCurvePV2012: expected {expected_curve!r}, found {curve!r}")

    return {
        "sidecar": str(path),
        "valid": not issues,
        "camera_profile": found.get("crs:CameraProfile"),
        "upright": found.get("crs:PerspectiveUpright"),
        "auto_tone": found.get("crs:AutoTone"),
        "white_balance": found.get("crs:WhiteBalance"),
        "luminance_noise": found.get("crs:LuminanceSmoothing"),
        "lens_profile": found.get("crs:LensProfileEnable"),
        "chromatic_aberration": found.get("crs:AutoLateralCA"),
        "curve": curve,
        "issues": issues,
    }


_CATALOG_CACHE: dict[str, Any] | None = None


def _lookup_key(value: str) -> str:
    return re.sub(r"[\s_\-]+", "", str(value)).casefold()


def load_parameter_catalog() -> dict[str, Any]:
    global _CATALOG_CACHE
    if _CATALOG_CACHE is None:
        if not PARAMETER_CATALOG_PATH.is_file():
            raise WorkflowError(f"参数目录文件缺失：{PARAMETER_CATALOG_PATH}")
        _CATALOG_CACHE = json.loads(PARAMETER_CATALOG_PATH.read_text(encoding="utf-8"))
    assert _CATALOG_CACHE is not None
    return _CATALOG_CACHE


def parameter_indexes() -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    catalog = load_parameter_catalog()
    index: dict[str, dict[str, Any]] = {}
    for parameter in catalog["parameters"]:
        names = {
            parameter["key"],
            parameter["xmp"],
            parameter["xmp"].split(":", 1)[-1],
            parameter["name_zh"],
            *parameter.get("aliases", []),
        }
        for name in names:
            index[_lookup_key(str(name))] = parameter
    ordered = sorted(
        catalog["parameters"],
        key=lambda item: max(
            [
                len(str(item["name_zh"])),
                *[len(str(alias)) for alias in item.get("aliases", [])],
            ]
        ),
        reverse=True,
    )
    return index, ordered


def resolve_parameter(name: str) -> dict[str, Any]:
    index, _ = parameter_indexes()
    parameter = index.get(_lookup_key(name))
    if not parameter:
        raise WorkflowError(f"不支持的 Camera Raw 参数：{name!r}")
    return parameter


def _clamp_or_error(
    parameter: dict[str, Any],
    value: float,
    *,
    clamp: bool,
) -> float:
    minimum = parameter.get("min")
    maximum = parameter.get("max")
    if minimum is not None and value < float(minimum):
        if not clamp:
            raise WorkflowError(
                f"{parameter['name_zh']} 必须大于等于 {minimum}，当前值为 {value}"
            )
        value = float(minimum)
    if maximum is not None and value > float(maximum):
        if not clamp:
            raise WorkflowError(
                f"{parameter['name_zh']} 必须小于等于 {maximum}，当前值为 {value}"
            )
        value = float(maximum)
    return value


def _round_to_step(parameter: dict[str, Any], value: float) -> float:
    step = parameter.get("step")
    if not step:
        return value
    minimum = float(parameter.get("min", 0))
    step_value = float(step)
    return minimum + round((value - minimum) / step_value) * step_value


def _parse_numeric(parameter: dict[str, Any], raw: Any) -> float:
    text = str(raw).strip()
    text = re.sub(r"(?i)\bEV\b", "", text)
    text = text.replace("档", "").replace("级", "").replace("%", "")
    text = text.replace("度", "").replace("°", "").replace(",", "")
    try:
        return float(text.strip())
    except ValueError as exc:
        raise WorkflowError(f"{parameter['name_zh']} 需要数字，收到 {raw!r}") from exc


def _format_numeric(parameter: dict[str, Any], value: float) -> str:
    value = _round_to_step(parameter, value)
    kind = parameter.get("type")
    fmt = parameter.get("format") or (
        "int" if kind == "integer" else "signed_decimal_2"
    )
    if fmt == "int":
        return str(round(value))
    if fmt == "decimal_3":
        return f"{value:.3f}"
    if fmt == "signed_decimal_1":
        return "0.0" if abs(value) < 0.00001 else f"{value:+.1f}"
    if fmt == "signed_decimal_2":
        return "0.00" if abs(value) < 0.00001 else f"{value:+.2f}"
    if fmt == "signed_int":
        rounded = round(value)
        return "0" if rounded == 0 else f"{rounded:+d}"
    return str(value)


def _parse_boolean(parameter: dict[str, Any], raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    key = _lookup_key(str(raw))
    true_values = {"true", "yes", "on", "1", "开", "开启", "是", "启用", "启用校正"}
    false_values = {"false", "no", "off", "0", "关", "关闭", "否", "禁用"}
    if key in {_lookup_key(value) for value in true_values}:
        return True
    if key in {_lookup_key(value) for value in false_values}:
        return False
    raise WorkflowError(f"{parameter['name_zh']} 需要 true/false，收到 {raw!r}")


def _format_boolean(parameter: dict[str, Any], value: bool) -> str:
    if parameter.get("format") == "bool_01":
        return "1" if value else "0"
    return "True" if value else "False"


def _parse_enum(parameter: dict[str, Any], raw: Any) -> str:
    raw_key = _lookup_key(str(raw))
    for canonical, aliases in parameter.get("values", {}).items():
        if raw_key == _lookup_key(canonical):
            return canonical
        if any(raw_key == _lookup_key(alias) for alias in aliases):
            return canonical
    choices = ", ".join(parameter.get("values", {}).keys())
    raise WorkflowError(
        f"{parameter['name_zh']} 必须是以下值之一：[{choices}]，收到 {raw!r}"
    )


def _enum_xmp_value(parameter: dict[str, Any], canonical: str) -> str:
    if parameter["key"] == "perspective_upright":
        return {
            "Off": "0",
            "Auto": "1",
            "Full": "2",
            "Level": "3",
            "Vertical": "4",
            "Guided": "5",
        }[canonical]
    return canonical


def format_parameter_value(
    parameter: dict[str, Any],
    raw: Any,
    *,
    clamp: bool,
) -> str:
    kind = parameter.get("type", "number")
    if kind in {"number", "integer"}:
        value = _clamp_or_error(parameter, _parse_numeric(parameter, raw), clamp=clamp)
        return _format_numeric(parameter, value)
    if kind == "boolean":
        return _format_boolean(parameter, _parse_boolean(parameter, raw))
    if kind == "enum":
        return _enum_xmp_value(parameter, _parse_enum(parameter, raw))
    if kind == "string":
        return str(raw)
    raise WorkflowError(f"不支持的参数类型：{kind}")


def _current_numeric(parameter: dict[str, Any], text: str) -> float:
    current = _attribute(text, parameter["xmp"])
    if current is None or current == "":
        return float(parameter.get("default", 0))
    return _parse_numeric(parameter, current)


def _change_to_value_and_mode(
    raw: Any,
    default_mode: str,
) -> tuple[Any, str]:
    if isinstance(raw, dict):
        mode = str(raw.get("mode", default_mode)).casefold()
        if "delta" in raw:
            return raw["delta"], "relative"
        if "value" in raw:
            return raw["value"], mode
        raise WorkflowError("调整对象必须包含 'value' 或 'delta'")
    return raw, default_mode


def load_adjustment_requests(
    args: argparse.Namespace,
) -> list[tuple[dict[str, Any], Any, str]]:
    requests_raw: list[tuple[str, Any, str]] = []
    if args.spec:
        spec_path = Path(args.spec).expanduser().resolve()
        if not spec_path.is_file():
            raise WorkflowError(f"调整规格文件不存在：{spec_path}")
        payload = json.loads(spec_path.read_text(encoding="utf-8"))
        default_mode = (
            str(payload.get("mode", args.mode)).casefold()
            if isinstance(payload, dict)
            else args.mode
        )
        if isinstance(payload, list):
            for item in payload:
                if not isinstance(item, dict) or "parameter" not in item:
                    raise WorkflowError("规格列表项必须包含 'parameter'")
                value, mode = _change_to_value_and_mode(item.get("value"), default_mode)
                requests_raw.append(
                    (str(item["parameter"]), value, str(item.get("mode", mode)))
                )
        elif isinstance(payload, dict) and "changes" in payload:
            for name, raw in payload["changes"].items():
                value, mode = _change_to_value_and_mode(raw, default_mode)
                requests_raw.append((str(name), value, mode))
        elif isinstance(payload, dict):
            for name, raw in payload.items():
                if name == "mode":
                    continue
                value, mode = _change_to_value_and_mode(raw, default_mode)
                requests_raw.append((str(name), value, mode))
        else:
            raise WorkflowError("调整规格必须是 JSON 对象或列表")

    for item in args.set or []:
        if "=" not in item:
            raise WorkflowError(f"--set 需要 key=value 格式，收到 {item!r}")
        name, raw = item.split("=", 1)
        requests_raw.append((name.strip(), raw.strip(), args.mode))

    if args.instruction:
        for parameter, value, mode in parse_instruction(args.instruction, args.mode):
            requests_raw.append((parameter["key"], value, mode))

    if not requests_raw:
        raise WorkflowError("没有提供调整内容，请使用 --set、--spec 或 --instruction")

    return [
        (resolve_parameter(name), value, mode) for name, value, mode in requests_raw
    ]


def parse_instruction(
    instruction: str,
    default_mode: str = "absolute",
) -> list[tuple[dict[str, Any], str, str]]:
    """尽力解析常见中文/英文 Camera Raw 描述。"""
    _, parameters = parameter_indexes()
    clauses = [
        part.strip() for part in re.split(r"[，,；;\n。]+", instruction) if part.strip()
    ]
    results: list[tuple[dict[str, Any], str, str]] = []
    relative_words = (
        "增加",
        "提高",
        "提升",
        "增强",
        "加强",
        "增大",
        "拉高",
        "减少",
        "降低",
        "减弱",
        "减小",
        "压低",
        "去除",
        "去掉",
        "加",
        "减",
        "increase",
        "decrease",
        "boost",
        "reduce",
        "relative",
        "相对",
    )
    absolute_words = (
        "设为",
        "设置为",
        "调到",
        "调整到",
        "改为",
        "变成",
        "到",
        "set to",
        "set as",
    )

    for clause in clauses:
        matches: list[tuple[int, int, dict[str, Any], str]] = []
        for parameter in parameters:
            aliases = [parameter["name_zh"], *parameter.get("aliases", [])]
            for alias in aliases:
                position = clause.casefold().find(str(alias).casefold())
                if position >= 0:
                    matches.append(
                        (position, position + len(str(alias)), parameter, str(alias))
                    )
        # 别名重叠时优先使用更长的别名。
        matches.sort(key=lambda item: (item[0], -(item[1] - item[0])))
        selected: list[tuple[int, int, dict[str, Any], str]] = []
        for match in matches:
            if any(
                not (match[1] <= kept[0] or match[0] >= kept[1])
                and len(match[3]) <= len(kept[3])
                for kept in selected
            ):
                continue
            if not any(kept[2]["key"] == match[2]["key"] for kept in selected):
                selected.append(match)

        numbers = list(re.finditer(r"[-+]?\d+(?:\.\d+)?", clause))
        for start, end, parameter, alias in selected:
            if parameter["type"] == "boolean":
                context = clause[
                    max(0, start - 16) : min(len(clause), end + 16)
                ].casefold()
                false_words = ("关闭", "禁用", "关闭", "否", "no", "off", "false")
                true_words = ("开启", "启用", "是", "on", "true", "yes")
                if any(word in context for word in false_words):
                    results.append((parameter, "false", "absolute"))
                elif any(word in context for word in true_words):
                    results.append((parameter, "true", "absolute"))
                continue
            if parameter["type"] == "enum":
                context = clause[
                    max(0, start - 16) : min(len(clause), end + 16)
                ].casefold()
                enum_match = None
                for canonical, aliases in parameter.get("values", {}).items():
                    candidates = [canonical, *aliases]
                    for candidate in candidates:
                        position = context.find(str(candidate).casefold())
                        if position >= 0:
                            size = len(str(candidate))
                            if enum_match is None or size > enum_match[0]:
                                enum_match = (size, canonical)
                if enum_match:
                    results.append((parameter, enum_match[1], "absolute"))
                continue
            if parameter["type"] == "string":
                continue
            if not numbers:
                continue
            best = min(
                numbers,
                key=lambda number: (
                    0 if number.start() >= end else 1,
                    abs(number.start() - end)
                    if number.start() >= end
                    else abs(start - number.end()),
                ),
            )
            lo = max(0, min(start, best.start()) - 20)
            hi = min(len(clause), max(end, best.end()) + 16)
            context = clause[lo:hi].casefold()
            if any(word in context for word in absolute_words):
                mode = "absolute"
                parsed_value = best.group(0)
            elif any(word in context for word in relative_words):
                mode = "relative"
                number_value = float(best.group(0))
                decrease_words = (
                    "减少",
                    "降低",
                    "减弱",
                    "减小",
                    "压低",
                    "去除",
                    "去掉",
                    "减",
                    "decrease",
                    "reduce",
                )
                increase_words = (
                    "增加",
                    "提高",
                    "提升",
                    "增强",
                    "加强",
                    "增大",
                    "拉高",
                    "加",
                    "increase",
                    "boost",
                )
                if any(word in context for word in decrease_words):
                    number_value = -abs(number_value)
                elif any(word in context for word in increase_words):
                    number_value = abs(number_value)
                parsed_value = f"{number_value:g}"
            else:
                mode = default_mode
                parsed_value = best.group(0)
            results.append((parameter, parsed_value, mode))
    if not results:
        raise WorkflowError(
            "无法解析该文本指令。为保证可靠性，请使用 key=value 或 JSON，"
            "例如：--set exposure=+0.5 --set highlights=-20"
        )
    return results


def apply_adjustment_requests(
    text: str,
    requests: list[tuple[dict[str, Any], Any, str]],
    *,
    clamp: bool,
) -> tuple[str, list[dict[str, str]]]:
    updates: dict[str, str] = {}
    details: list[dict[str, str]] = []
    for parameter, raw, requested_mode in requests:
        mode = requested_mode.casefold()
        if mode not in {"absolute", "relative"}:
            raise WorkflowError(f"未知的调整模式：{requested_mode!r}")
        if mode == "relative":
            if not parameter.get("relative_supported", True):
                raise WorkflowError(f"{parameter['name_zh']} 不支持相对调整")
            if parameter.get("type", "number") not in {"number", "integer"}:
                raise WorkflowError(f"{parameter['name_zh']} 不支持相对调整")
            current = _current_numeric(parameter, text)
            delta = _parse_numeric(parameter, raw)
            value = current + delta
            formatted = format_parameter_value(parameter, value, clamp=clamp)
            details.append(
                {
                    "key": parameter["key"],
                    "name_zh": parameter["name_zh"],
                    "mode": "relative",
                    "delta": str(raw),
                    "before": _format_numeric(parameter, current),
                    "after": formatted,
                }
            )
        else:
            formatted = format_parameter_value(parameter, raw, clamp=clamp)
            details.append(
                {
                    "key": parameter["key"],
                    "name_zh": parameter["name_zh"],
                    "mode": "absolute",
                    "after": formatted,
                }
            )
        updates[parameter["xmp"]] = formatted

    if any(key in updates for key in ("crs:Temperature", "crs:Tint")):
        updates.setdefault("crs:WhiteBalance", "Custom")
    text = _set_attrs(text, updates)
    text = _set_attrs(text, {"crs:HasSettings": "True", "crs:AlreadyApplied": "False"})
    return text, details


def find_photoshop(explicit: str | None = None) -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    for key in ("PHOTOSHOP_EXE", "PHOTOSHOP_APP"):
        value = os.environ.get(key)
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
        if candidate.is_file() or candidate.is_dir():
            return candidate.resolve()
    return None


def find_lightroom(explicit: str | None = None) -> Path | None:
    """定位 Lightroom Classic；仅用于 plan 报告，不参与 sidecar 写入。"""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    for key in ("LIGHTROOM_EXE", "LIGHTROOM_APP"):
        value = os.environ.get(key)
        if value:
            candidates.append(Path(value).expanduser())

    if platform.system() == "Darwin":
        candidates.append(
            Path("/Applications/Adobe Lightroom Classic/Adobe Lightroom Classic.app")
        )
        candidates.extend(
            sorted(
                Path("/Applications").glob(
                    "Adobe Lightroom Classic*/Adobe Lightroom Classic.app"
                )
            )
        )
    elif platform.system() == "Windows":
        roots = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
        ]
        for root in roots:
            if root.is_dir():
                candidates.append(
                    Path(root) / "Adobe" / "Adobe Lightroom Classic" / "Lightroom.exe"
                )
                candidates.extend(
                    sorted(root.glob("Adobe/Adobe Lightroom Classic*/Lightroom.exe"))
                )

    for candidate in candidates:
        if candidate.is_file() or candidate.is_dir():
            return candidate.resolve()
    return None


def _selected_files(args: argparse.Namespace) -> list[Path]:
    folder = resolve_folder(args.folder)
    files = iter_raw_files(
        folder,
        recursive=args.recursive,
        include_dng=bool(getattr(args, "include_dng", False)),
    )
    start = max(0, int(getattr(args, "start", 0)))
    limit = max(0, int(getattr(args, "limit", 0)))
    if start > 0:
        files = files[start:]
    if limit > 0:
        files = files[:limit]
    return files


def _dng_skipped(args: argparse.Namespace) -> list[Path]:
    """返回被默认跳过的 DNG（显式 --include-dng 时不跳过）。"""
    if bool(getattr(args, "include_dng", False)):
        return []
    folder = resolve_folder(args.folder)
    files = iter_dng_files(folder, recursive=args.recursive)
    limit = max(0, int(getattr(args, "limit", 0)))
    if limit > 0:
        files = files[:limit]
    return files


def _dng_note(dng_count: int) -> str | None:
    if dng_count <= 0:
        return None
    return (
        f"跳过 {dng_count} 个 DNG：Lightroom Classic 把设置嵌入 DNG 文件本身，不读取 "
        ".xmp sidecar；Camera Raw 默认同样写入 DNG。若 Camera Raw 已设为“存储于 sidecar”，"
        "可显式传入 --include-dng 强制生成（仅 Camera Raw 场景）。"
    )


def command_plan(args: argparse.Namespace) -> int:
    folder = resolve_folder(args.folder)
    files = iter_raw_files(
        folder, recursive=args.recursive, include_dng=args.include_dng
    )
    if args.limit > 0:
        files = files[: args.limit]
    dng_skipped = _dng_skipped(args)
    settings = settings_from_namespace(args)
    preset_path, preset_state = resolve_preset(args.preset, target=args.target)
    template_path = resolve_template(args.template)
    sidecars = [sidecar_path(raw) for raw in files]
    photoshop = find_photoshop(args.photoshop)
    lightroom = find_lightroom(getattr(args, "lightroom", None))
    report = {
        "skill_version": VERSION,
        "platform": platform.system(),
        "target": args.target,
        "target_profile": target_profile(args.target),
        "folder": str(folder),
        "recursive": bool(args.recursive),
        "raw_count": len(files),
        "sidecar_count": sum(path.is_file() for path in sidecars),
        "dng_skipped": len(dng_skipped),
        "dng_note": _dng_note(len(dng_skipped)),
        "include_dng": bool(args.include_dng),
        "preset_requested": args.preset,
        "preset_state": preset_state,
        "preset_path": str(preset_path) if preset_path else None,
        "preset_search_roots": [str(root) for root in preset_search_roots(args.target)],
        "template_path": str(template_path) if template_path else None,
        "settings": settings,
        "photoshop": str(photoshop) if photoshop else None,
        "lightroom_classic": str(lightroom) if lightroom else None,
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(f"文件夹：{report['folder']}")
    print(f"目标应用：{report['target']}（{report['target_profile']['display_name']}）")
    print(f"RAW 数量：{report['raw_count']}  已有 sidecar：{report['sidecar_count']}")
    if dng_skipped:
        print(f"DNG 跳过：{len(dng_skipped)}（{_dng_note(len(dng_skipped))}）")
    print(f"配置文件：{settings['camera_profile']}  Upright：{settings['upright']}")
    print(f"预设：{args.preset}（{preset_state}）")
    if preset_path:
        print(f"预设文件：{preset_path}")
    if template_path:
        print(f"模板文件：{template_path}")
    print(f"Photoshop / Camera Raw：{report['photoshop'] or '未找到'}")
    print(f"Lightroom Classic：{report['lightroom_classic'] or '未找到'}")
    return 0


def command_apply(args: argparse.Namespace) -> int:
    folder = resolve_folder(args.folder)
    files = _selected_files(args)
    dng_skipped = _dng_skipped(args)
    if not files:
        message = "未找到可写入 sidecar 的 RAW 文件"
        note = _dng_note(len(dng_skipped))
        if note:
            message = f"{message}；{note}"
        print(
            json.dumps(
                {
                    "folder": str(folder),
                    "target": args.target,
                    "applied": 0,
                    "dng_skipped": len(dng_skipped),
                    "message": message,
                },
                ensure_ascii=False,
            )
        )
        return 0

    settings = settings_from_namespace(args)
    preset_path, preset_state = resolve_preset(args.preset, target=args.target)
    template_path = resolve_template(args.template)
    text = build_sidecar_text(preset_path, settings, template_path=template_path)
    applied: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    warnings: list[str] = []

    for raw in files:
        sidecar = sidecar_path(raw)
        if sidecar.exists() and not args.overwrite:
            skipped.append(
                {"file": str(raw), "sidecar": str(sidecar), "reason": "sidecar exists"}
            )
            continue
        if not args.dry_run:
            write_atomic(sidecar, text)
        applied.append({"file": str(raw), "sidecar": str(sidecar)})

    dng_note = _dng_note(len(dng_skipped))
    if dng_note:
        warnings.append(dng_note)
    if args.include_dng and any(
        raw.suffix.lower() in EMBEDDED_ONLY_EXTENSIONS for raw in files
    ):
        warnings.append(
            "已按 --include-dng 为 DNG 写入 sidecar：仅适用 Camera Raw 将设置存储为 sidecar 的场景，"
            "Lightroom Classic 不会读取 DNG 的 .xmp sidecar。"
        )
    if args.target in {"auto", "lightroom-classic"} and settings["auto_tone"]:
        warnings.append(
            "crs:AutoTone 是 Camera Raw 的持久开关；Lightroom Classic 不保证持久化该属性，"
            "若需 Lightroom 端确定性结果，建议显式设置曝光/高光/阴影等滑块或使用 --no-auto。"
        )

    report = {
        "folder": str(folder),
        "target": args.target,
        "target_profile": target_profile(args.target),
        "dry_run": bool(args.dry_run),
        "overwrite": bool(args.overwrite),
        "preset_state": preset_state,
        "preset_path": str(preset_path) if preset_path else None,
        "template_path": str(template_path) if template_path else None,
        "settings": settings,
        "applied": len(applied),
        "skipped": len(skipped),
        "dng_skipped": len(dng_skipped),
        "include_dng": bool(args.include_dng),
        "applied_files": applied,
        "skipped_files": skipped,
        "warnings": warnings,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def command_inspect(args: argparse.Namespace) -> int:
    settings = settings_from_namespace(args)
    if args.path:
        target = Path(args.path).expanduser().resolve()
        if not target.exists():
            raise WorkflowError(f"路径不存在：{target}")
        if target.is_file():
            paths = [
                target if target.suffix.casefold() == ".xmp" else sidecar_path(target)
            ]
        else:
            paths = [
                sidecar_path(raw)
                for raw in iter_raw_files(
                    target, recursive=args.recursive, include_dng=args.include_dng
                )
            ]
    else:
        folder = resolve_folder(args.folder)
        paths = [
            sidecar_path(raw)
            for raw in iter_raw_files(
                folder, recursive=args.recursive, include_dng=args.include_dng
            )
        ]

    if args.limit > 0:
        paths = paths[: args.limit]
    results = [
        inspect_sidecar(path, expected=settings) for path in paths if path.is_file()
    ]
    missing = [str(path) for path in paths if not path.is_file()]
    invalid = [item for item in results if not item["valid"]]
    dng_skipped = _dng_skipped(args) if not args.path else []
    report = {
        "target": args.target,
        "target_profile": target_profile(args.target),
        "checked": len(results),
        "missing": len(missing),
        "valid": len(results) - len(invalid),
        "invalid": len(invalid),
        "dng_skipped": len(dng_skipped),
        "dng_note": _dng_note(len(dng_skipped)),
        "missing_paths": missing,
        "results": results,
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"已检查 {report['checked']}  有效 {report['valid']}  "
            f"无效 {report['invalid']}  缺失 {report['missing']}"
        )
        for item in invalid:
            print(f"\n{item['sidecar']}")
            for issue in item["issues"]:
                print(f"  - {issue}")
        for path in missing:
            print(f"\n缺失 sidecar：{path}")
    return 0 if not invalid and not missing else 1


def command_open(args: argparse.Namespace) -> int:
    files = _selected_files(args)
    if not files:
        raise WorkflowError("未找到 RAW 文件")
    photoshop = find_photoshop(args.photoshop)
    if not photoshop:
        raise WorkflowError("未找到 Adobe Photoshop，请显式传入 --photoshop")

    batches = [
        files[index : index + max(1, min(args.batch_size, 50))]
        for index in range(0, len(files), max(1, min(args.batch_size, 50)))
    ]
    if args.dry_run:
        print(
            json.dumps(
                {
                    "photoshop": str(photoshop),
                    "batches": [[str(p) for p in b] for b in batches],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    for batch in batches:
        if platform.system() == "Darwin":
            proc = _run(
                ["open", "-a", str(photoshop), *[str(path) for path in batch]],
                timeout=60,
            )
            if proc.returncode != 0:
                raise WorkflowError(proc.stderr.strip() or "无法打开 Photoshop")
        elif platform.system() == "Windows":
            subprocess.Popen([str(photoshop), *[str(path) for path in batch]])
        else:
            raise WorkflowError("仅 macOS 和 Windows 支持原生打开 Photoshop")
    print(f"已使用 {photoshop} 分 {len(batches)} 批打开 {len(files)} 个 RAW 文件")
    return 0


def command_parameters(args: argparse.Namespace) -> int:
    catalog = load_parameter_catalog()
    parameters = catalog["parameters"]
    if args.group:
        wanted = args.group.casefold()
        parameters = [item for item in parameters if item["group"].casefold() == wanted]
    if not args.include_low_frequency:
        parameters = [item for item in parameters if item.get("high_frequency", True)]
    if args.search:
        needle = args.search.casefold()
        parameters = [
            item
            for item in parameters
            if needle in json.dumps(item, ensure_ascii=False).casefold()
        ]

    payload = {
        "version": catalog["version"],
        "count": len(parameters),
        "unsupported": catalog.get("unsupported", []),
        "targets": catalog.get("targets", {}),
        "compat_overrides": catalog.get("compat_overrides", {}),
        "parameters": parameters,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"支持的高频参数数量：{len(parameters)}")
    print("参数 key | 中文名 | XMP | 范围 | 单位")
    for item in parameters:
        if "min" in item and "max" in item:
            value_range = f"{item['min']}..{item['max']}"
        else:
            value_range = "string/enum"
        print(
            f"{item['key']} | {item['name_zh']} | {item['xmp']} | "
            f"{value_range} | {item.get('unit', '')}"
        )
    if catalog.get("unsupported"):
        print("\n文本调整暂不支持：")
        for item in catalog["unsupported"]:
            print(f"  - {item}")
    print(
        "\n目标应用：auto（双端兼容）/ camera-raw / lightroom-classic；详见 targets 命令。"
    )
    return 0


def command_targets(args: argparse.Namespace) -> int:
    catalog = load_parameter_catalog()
    payload = {
        "skill_version": VERSION,
        "shared_engine": catalog.get("shared_engine", ""),
        "targets": catalog.get("targets", {}),
        "target_differences": catalog.get("target_differences", {}),
        "compat_overrides": catalog.get("compat_overrides", {}),
        "unsupported": catalog.get("unsupported", []),
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(f"ps-skill {VERSION} 目标应用支持")
    print(catalog.get("shared_engine", ""))
    print("\n目标：")
    for key, item in payload["targets"].items():
        print(f"  - {key}: {item.get('display_name', '')}（{item.get('support', '')}）")
        for note in item.get("notes", []):
            print(f"      · {note}")
    print("\n主要差异：")
    for group, items in payload["target_differences"].items():
        if not isinstance(items, list):
            continue
        print(f"  [{group}]")
        for item in items:
            if isinstance(item, dict):
                label = item.get("item") or item.get("key") or ""
                detail = item.get("difference") or item.get("note") or ""
                print(f"    · {label}: {detail}")
    return 0


def command_adjust(args: argparse.Namespace) -> int:
    folder = resolve_folder(args.folder)
    files = _selected_files(args)
    dng_skipped = _dng_skipped(args)
    if not files:
        note = _dng_note(len(dng_skipped))
        raise WorkflowError(
            "未找到可调整 sidecar 的 RAW 文件" + (f"；{note}" if note else "")
        )

    requests = load_adjustment_requests(args)
    missing = [str(path) for path in files if not sidecar_path(path).is_file()]
    if missing:
        preview = ", ".join(missing[:5])
        raise WorkflowError(
            f"{len(missing)} selected raw file(s) have no XMP sidecar. "
            f"请先运行核心 apply 命令。示例：{preview}"
        )

    applied: list[dict[str, Any]] = []
    for raw in files:
        sidecar = sidecar_path(raw)
        original = sidecar.read_text(encoding="utf-8")
        adjusted, changes = apply_adjustment_requests(
            original,
            requests,
            clamp=args.clamp,
        )
        if not args.dry_run:
            write_atomic(sidecar, adjusted)
        applied.append(
            {
                "file": str(raw),
                "sidecar": str(sidecar),
                "changes": changes,
            }
        )

    report = {
        "folder": str(folder),
        "target": args.target,
        "target_profile": target_profile(args.target),
        "dry_run": bool(args.dry_run),
        "clamp": bool(args.clamp),
        "files": len(files),
        "changes_per_file": len(requests),
        "dng_skipped": len(dng_skipped),
        "dng_note": _dng_note(len(dng_skipped)),
        "applied": applied,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _add_target_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--target",
        default=DEFAULT_TARGET,
        help="目标应用：auto（双端兼容，默认）/ camera-raw / lightroom-classic。",
    )
    parser.add_argument(
        "--include-dng",
        action="store_true",
        help="为 DNG 也生成 .xmp sidecar（仅 Camera Raw 设为 sidecar 存储时有效；Lightroom Classic 不读）。",
    )


def _add_settings_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--profile", default=DEFAULT_PROFILE)
    parser.add_argument(
        "--upright",
        default=DEFAULT_UPRIGHT,
        choices=[
            "Off",
            "Auto",
            "Full",
            "Level",
            "Vertical",
            "Guided",
            "0",
            "1",
            "2",
            "3",
            "4",
            "5",
        ],
    )
    parser.add_argument("--auto", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--white-balance", default=DEFAULT_WHITE_BALANCE)
    parser.add_argument("--luminance-noise", type=int, default=DEFAULT_LUMINANCE_NOISE)
    parser.add_argument(
        "--lens-profile-correction",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    parser.add_argument(
        "--remove-chromatic-aberration",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    parser.add_argument(
        "--protect-detail", action=argparse.BooleanOptionalAction, default=True
    )


def build_parser() -> argparse.ArgumentParser:
    parser = ChineseArgumentParser(
        prog="psraw",
        description="跨平台 Camera Raw / Lightroom Classic 共用的 XMP 批量调整流程。",
    )
    parser.add_argument(
        "--version", action="version", version=VERSION, help="显示版本号并退出"
    )
    sub = parser.add_subparsers(
        dest="command",
        required=True,
        parser_class=ChineseArgumentParser,
    )

    plan = sub.add_parser("plan", help="显示解析后的文件、预设和设置。")
    plan.add_argument("--folder", default=".")
    plan.add_argument("--recursive", action="store_true")
    plan.add_argument("--limit", type=int, default=0)
    plan.add_argument("--preset", default="auto")
    plan.add_argument(
        "--template",
        default=None,
        help="未合并预设时使用的目标版本原生 XMP 模板。",
    )
    plan.add_argument("--photoshop", default=None)
    plan.add_argument(
        "--lightroom",
        default=None,
        help="Lightroom Classic 应用路径（仅用于 plan 报告）。",
    )
    plan.add_argument("--json", action="store_true")
    _add_settings_arguments(plan)
    _add_target_arguments(plan)
    plan.set_defaults(func=command_plan)

    apply_parser = sub.add_parser("apply", help="写入无损 XMP sidecar。")
    apply_parser.add_argument("--folder", default=".")
    apply_parser.add_argument("--recursive", action="store_true")
    apply_parser.add_argument("--preset", default="auto")
    apply_parser.add_argument(
        "--template",
        default=None,
        help="未合并预设时使用的目标版本原生 XMP 模板。",
    )
    apply_parser.add_argument("--overwrite", action="store_true")
    apply_parser.add_argument("--dry-run", action="store_true")
    apply_parser.add_argument("--limit", type=int, default=0)
    _add_settings_arguments(apply_parser)
    _add_target_arguments(apply_parser)
    apply_parser.set_defaults(func=command_apply)

    inspect = sub.add_parser("inspect", help="验证已有 XMP sidecar。")
    inspect.add_argument("--folder", default=".")
    inspect.add_argument("--path", default=None)
    inspect.add_argument("--recursive", action="store_true")
    inspect.add_argument("--limit", type=int, default=0)
    inspect.add_argument("--json", action="store_true")
    _add_settings_arguments(inspect)
    _add_target_arguments(inspect)
    inspect.set_defaults(func=command_inspect)

    open_parser = sub.add_parser(
        "open",
        help="在 Photoshop 中打开 RAW 文件做视觉检查（Lightroom Classic 请走导入流程）。",
    )
    open_parser.add_argument("--folder", default=".")
    open_parser.add_argument("--recursive", action="store_true")
    open_parser.add_argument("--start", type=int, default=0)
    open_parser.add_argument("--limit", type=int, default=0)
    open_parser.add_argument("--batch-size", type=int, default=20)
    open_parser.add_argument("--photoshop", default=None)
    open_parser.add_argument("--dry-run", action="store_true")
    _add_target_arguments(open_parser)
    open_parser.set_defaults(func=command_open)

    parameters_parser = sub.add_parser(
        "parameters",
        help="列出支持的 Camera Raw 参数及范围。",
    )
    parameters_parser.add_argument("--group", default=None)
    parameters_parser.add_argument("--search", default=None)
    parameters_parser.add_argument("--include-low-frequency", action="store_true")
    parameters_parser.add_argument("--json", action="store_true")
    parameters_parser.set_defaults(func=command_parameters)

    adjust_parser = sub.add_parser(
        "adjust",
        help="根据 JSON、key=value 或文本，仅调整指定的 Camera Raw 参数。",
    )
    adjust_parser.add_argument("--folder", default=".")
    adjust_parser.add_argument("--recursive", action="store_true")
    adjust_parser.add_argument("--start", type=int, default=0)
    adjust_parser.add_argument("--limit", type=int, default=0)
    adjust_parser.add_argument("--spec", default=None)
    adjust_parser.add_argument("--set", action="append", default=[])
    adjust_parser.add_argument("--instruction", default=None)
    adjust_parser.add_argument(
        "--mode", choices=["absolute", "relative"], default="absolute"
    )
    adjust_parser.add_argument("--clamp", action="store_true")
    adjust_parser.add_argument("--dry-run", action="store_true")
    _add_target_arguments(adjust_parser)
    adjust_parser.set_defaults(func=command_adjust)

    targets_parser = sub.add_parser(
        "targets",
        help="显示 Camera Raw 与 Lightroom Classic 的适配差异矩阵。",
    )
    targets_parser.add_argument("--json", action="store_true")
    targets_parser.set_defaults(func=command_targets)

    common_help = {
        "folder": "RAW 文件所在目录。",
        "recursive": "递归处理子目录。",
        "limit": "最多处理的文件数量；0 表示不限制。",
        "start": "跳过前 N 个文件。",
        "preset": "预设名称、路径、auto 或 none。",
        "overwrite": "明确允许覆盖已有 sidecar 或输出文件。",
        "dry_run": "只预览，不写入文件。",
        "profile": "Camera Raw 相机配置文件名称。",
        "upright": "几何校正模式；默认关闭。",
        "auto": "是否开启 Camera Raw 自动调整。",
        "white_balance": "白平衡模式，例如 As Shot 或 Custom。",
        "luminance_noise": "明亮度降噪数值，范围 0-100。",
        "lens_profile_correction": "是否启用配置文件镜头矫正。",
        "remove_chromatic_aberration": "是否删除色差。",
        "protect_detail": "是否写入端点保护曲线。",
        "path": "要检查的单个 RAW 或 XMP 路径。",
        "json": "以 JSON 格式输出。",
        "photoshop": "Photoshop 应用或可执行文件路径。",
        "batch_size": "每批打开的文件数量。",
        "group": "只显示指定参数分组。",
        "search": "按中文名、key、XMP 字段或别名搜索。",
        "include_low_frequency": "同时显示低频扩展参数。",
        "spec": "JSON 调整规格文件。",
        "set": "按键值设置参数，格式为 key=value，可重复使用。",
        "instruction": "使用中文或英文描述调整需求。",
        "mode": "绝对调整 absolute 或相对调整 relative。",
        "clamp": "超出范围时自动截断，而不是报错。",
        "target": "目标应用：auto（双端兼容，默认）/ camera-raw / lightroom-classic。",
        "include_dng": "为 DNG 也生成 .xmp sidecar（仅 Camera Raw 设为 sidecar 存储时有效）。",
        "lightroom": "Lightroom Classic 应用路径（仅用于 plan 报告）。",
    }
    for child in (
        plan,
        apply_parser,
        inspect,
        open_parser,
        parameters_parser,
        adjust_parser,
        targets_parser,
    ):
        child._positionals.title = "参数"
        child._optionals.title = "选项"
        for action in child._actions:
            if action.dest in common_help:
                action.help = common_help[action.dest]

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if hasattr(args, "target"):
            args.target = normalize_target(args.target)
        return int(args.func(args))
    except (WorkflowError, OSError, subprocess.SubprocessError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
