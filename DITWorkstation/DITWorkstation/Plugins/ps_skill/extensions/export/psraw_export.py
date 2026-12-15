#!/usr/bin/env python3
"""ps-skill 的可选 Photoshop Camera Raw 导出扩展。

核心技能只负责写入和验证 sidecar；只有明确需要由 Photoshop Camera Raw 渲染 JPEG 时，
才应显式调用本扩展。适配器只驱动 Photoshop Camera Raw，不适用于 Lightroom Classic。
"""

from __future__ import annotations

import argparse
import platform
import shutil
import subprocess
import sys
from pathlib import Path

EXTENSION_DIR = Path(__file__).resolve().parent
CORE_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(CORE_SCRIPTS))
from psraw import (  # type: ignore[reportMissingImports]
    ChineseArgumentParser,
    WorkflowError,
    iter_raw_files,
    resolve_folder,
    sidecar_path,
)


def _files(args: argparse.Namespace) -> list[Path]:
    folder = resolve_folder(args.folder)
    files = iter_raw_files(folder, recursive=args.recursive)
    if args.start > 0:
        files = files[args.start :]
    if args.limit > 0:
        files = files[: args.limit]
    return files


def main(argv: list[str] | None = None) -> int:
    parser = ChineseArgumentParser(
        prog="psraw-export",
        description="可选的 Photoshop Camera Raw 导出扩展（仅 Photoshop Camera Raw；Lightroom Classic 请用自身导出）。",
    )
    parser.add_argument("--folder", default=".", help="RAW 文件所在目录。")
    parser.add_argument("--output", required=True, help="导出目录。")
    parser.add_argument("--recursive", action="store_true", help="递归处理子目录。")
    parser.add_argument("--start", type=int, default=0, help="跳过前 N 个文件。")
    parser.add_argument("--limit", type=int, default=0, help="最多处理的文件数量。")
    parser.add_argument(
        "--batch-size", type=int, default=20, help="每批打开的文件数量。"
    )
    parser.add_argument(
        "--photoshop", default=None, help="Photoshop 应用或可执行文件路径。"
    )
    parser.add_argument("--overwrite", action="store_true", help="允许覆盖已有输出。")
    parser.add_argument(
        "--allow-missing-sidecars", action="store_true", help="允许缺少 sidecar。"
    )
    parser.add_argument("--dry-run", action="store_true", help="只预览，不导出。")
    args = parser.parse_args(argv)

    files = _files(args)
    if not files:
        raise WorkflowError("未找到 RAW 文件")

    missing_sidecars = [raw for raw in files if not sidecar_path(raw).is_file()]
    if missing_sidecars and not args.allow_missing_sidecars:
        preview = ", ".join(str(raw) for raw in missing_sidecars[:5])
        raise WorkflowError(
            f"{len(missing_sidecars)} 个所选 RAW 文件缺少 XMP sidecar。"
            f"请先运行核心 apply 命令，或传入 --allow-missing-sidecars。"
            f"示例：{preview}"
        )

    folder = str(resolve_folder(args.folder))
    output = str(Path(args.output).expanduser().resolve())
    system = platform.system()
    if system == "Darwin":
        adapter = EXTENSION_DIR / "export_camera_raw_macos.py"
        command = [
            sys.executable,
            str(adapter),
            "--folder",
            folder,
            "--output",
            output,
            "--batch-size",
            str(args.batch_size),
            "--start",
            str(args.start),
            "--limit",
            str(args.limit),
        ]
        if args.recursive:
            command.append("--recursive")
        if args.photoshop:
            command.extend(["--photoshop-app", args.photoshop])
        if args.overwrite:
            command.append("--overwrite")
        if args.allow_missing_sidecars:
            command.append("--allow-missing-sidecars")
        if args.dry_run:
            command.append("--dry-run")
    elif system == "Windows":
        adapter = EXTENSION_DIR / "export_camera_raw_windows.ps1"
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            raise WorkflowError("未找到 PowerShell")
        command = [
            shell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(adapter),
            "-Folder",
            folder,
            "-Output",
            output,
            "-BatchSize",
            str(args.batch_size),
            "-Start",
            str(args.start),
            "-Limit",
            str(args.limit),
        ]
        if args.recursive:
            command.append("-Recursive")
        if args.photoshop:
            command.extend(["-Photoshop", args.photoshop])
        if args.overwrite:
            command.append("-Overwrite")
        if args.allow_missing_sidecars:
            command.append("-AllowMissingSidecars")
        if args.dry_run:
            command.append("-DryRun")
    else:
        raise WorkflowError(
            "可选的 Camera Raw 导出扩展仅支持 macOS 和 Windows。"
            "核心技能的 plan/apply/inspect/parameters/adjust 流程仍可在 Linux 上使用。"
        )

    if not adapter.is_file():
        raise WorkflowError(f"缺少导出适配器：{adapter}")
    return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (WorkflowError, OSError, subprocess.SubprocessError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
