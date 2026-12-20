#!/usr/bin/env python3
"""打包依赖/架构/冒烟检查脚本。

用法：
    python build/verify_bundle_dependencies.py --tools-only
    python build/verify_bundle_dependencies.py --app dist/DITWorkstation.app
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

REQUIRED_INFO_KEYS = (
    "NSDesktopFolderUsageDescription",
    "NSDocumentsFolderUsageDescription",
    "NSDownloadsFolderUsageDescription",
    "NSRemovableVolumesUsageDescription",
    "NSNetworkVolumesUsageDescription",
)


def run_capture(command: list[str], timeout: int = 10) -> tuple[int, str]:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return result.returncode, (result.stdout or "") + (result.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)


def binary_arches(path: Path) -> list[str]:
    if platform.system() != "Darwin":
        return [platform.machine()]
    code, output = run_capture(["lipo", "-archs", str(path)])
    if code != 0:
        return []
    return output.strip().split()


def tool_version(path: Path) -> str:
    code, output = run_capture([str(path), "-version"])
    if code != 0:
        return ""
    lines = output.strip().splitlines()
    return lines[0] if lines else ""


def check_tools(report: dict) -> list[str]:
    errors: list[str] = []
    host_arch = platform.machine()
    for name in ("ffmpeg", "ffprobe"):
        found = shutil.which(name)
        entry = {"path": found or "", "version": "", "arches": []}
        if not found:
            errors.append(f"缺少外部工具: {name}")
            report["tools"][name] = entry
            continue
        tool_path = Path(found).resolve()
        entry["version"] = tool_version(tool_path)
        entry["arches"] = binary_arches(tool_path)
        if not entry["version"]:
            errors.append(f"{name} 无法执行 -version")
        if platform.system() == "Darwin" and entry["arches"]:
            if host_arch not in entry["arches"]:
                errors.append(
                    f"{name} 架构 {entry['arches']} 与当前构建主机 {host_arch} 不一致"
                )
        report["tools"][name] = entry
    if platform.system() == "Darwin":
        mediainfo = shutil.which("mediainfo")
        report["tools"]["mediainfo"] = mediainfo or ""
        if not mediainfo:
            errors.append("缺少 mediainfo 依赖")
    return errors


def check_macos_app(app: Path, report: dict) -> list[str]:
    errors: list[str] = []
    contents = app / "Contents"
    executable = contents / "MacOS" / "DITWorkstation"
    if not executable.exists():
        errors.append(f"应用可执行文件缺失: {executable}")
        return errors
    frameworks = contents / "Frameworks"
    app_arches = binary_arches(executable)
    report["app_arches"] = app_arches
    if not app_arches:
        errors.append("无法识别应用可执行文件架构")
    for tool in ("ffmpeg", "ffprobe"):
        matches = list(contents.rglob(tool))
        executables = [p for p in matches if p.is_file() and os.access(p, os.X_OK)]
        report["bundled"][tool] = [str(p) for p in executables]
        if not executables:
            errors.append(f".app 内未打包 {tool}")
            continue
        tool_arches = binary_arches(executables[0])
        report["bundled"][f"{tool}_arches"] = tool_arches
        if app_arches and tool_arches and not set(app_arches) & set(tool_arches):
            errors.append(f"{tool} 架构 {tool_arches} 与应用 {app_arches} 不一致")
    media_libs = [
        p
        for p in frameworks.rglob("*mediainfo*")
        if p.is_file() and p.suffix == ".dylib"
    ]
    report["bundled"]["mediainfo"] = [str(p) for p in media_libs]
    if not media_libs:
        errors.append(".app 内未打包 libmediainfo 动态库")
    # 检查动态库是否残留 Homebrew 绝对路径（干净机器会加载失败）
    non_portable: list[str] = []
    for candidate in [executable, *media_libs]:
        code, output = run_capture(["otool", "-L", str(candidate)])
        if code != 0:
            continue
        for line in output.splitlines()[1:]:
            dependency = line.strip().split(" ", 1)[0]
            if dependency.startswith(("/opt/homebrew/", "/usr/local/")):
                non_portable.append(f"{candidate.name} -> {dependency}")
    report["non_portable_dependencies"] = non_portable
    if non_portable:
        errors.append(
            "存在未重写的 Homebrew 绝对依赖路径: " + "; ".join(non_portable[:5])
        )
    info_plist = contents / "Info.plist"
    if not info_plist.exists():
        errors.append("Info.plist 缺失")
    else:
        with open(info_plist, "rb") as fh:
            info = plistlib.load(fh)
        missing = [key for key in REQUIRED_INFO_KEYS if key not in info]
        report["info_plist_missing_keys"] = missing
        if missing:
            errors.append(f"Info.plist 缺少隐私说明字段: {missing}")
    if executable.exists():
        code, output = run_capture([str(executable), "--dependency-check"], timeout=30)
        report["dependency_check_exit"] = code
        report["dependency_check_output"] = output[-2000:]
        if code != 0:
            errors.append("打包产物 --dependency-check 冒烟检查失败")
    return errors


def check_windows_app(exe: Path, report: dict) -> list[str]:
    """Windows 打包产物冒烟：用最小 PATH 启动，确认内置 ffmpeg/ffprobe 可用。"""
    errors: list[str] = []
    if not exe.exists():
        errors.append(f"产物不存在: {exe}")
        return errors
    env = dict(os.environ)
    system_root = env.get("SystemRoot") or r"C:\Windows"
    env["PATH"] = os.pathsep.join([os.path.join(system_root, "System32"), system_root])
    try:
        result = subprocess.run(
            [str(exe), "--dependency-check"],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        errors.append(f"Windows 冒烟启动失败: {exc}")
        return errors
    report["dependency_check_exit"] = result.returncode
    report["dependency_check_output"] = ((result.stdout or "") + (result.stderr or ""))[
        -2000:
    ]
    if result.returncode != 0:
        errors.append("Windows 打包产物 --dependency-check 冒烟检查失败")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools-only", action="store_true")
    parser.add_argument("--app", type=Path, default=None)
    args = parser.parse_args()

    report: dict = {
        "platform": platform.system(),
        "host_arch": platform.machine(),
        "tools": {},
        "bundled": {},
    }
    errors = check_tools(report)
    if args.app is not None:
        if platform.system() == "Darwin":
            errors.extend(check_macos_app(args.app, report))
        elif platform.system() == "Windows":
            errors.extend(check_windows_app(args.app, report))
        elif not args.app.exists():
            errors.append(f"产物不存在: {args.app}")
    report["errors"] = errors
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
